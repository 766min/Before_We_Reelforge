"""표를 순서대로 만들고 바꾼다. 시험용 DB는 CI에만 있다. 시험마다 빈 DB를 새로 만든다."""

import os
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from adapters import migrate
from adapters.checkpoint import open_locked
from adapters.db import connect
from common.exceptions import FatalError, RetryableError

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
FILES = ["0001_app_settings.sql", "0002_documents.sql"]


@pytest.fixture
def empty_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    url = os.environ["DATABASE_URL"]
    name = "bef65_" + os.urandom(4).hex()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create database {name}".encode())
        monkeypatch.setenv("DATABASE_URL", make_conninfo(url, dbname=name))
        yield
        conn.execute(f"drop database {name} with (force)".encode())


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(migrate, "FOLDER", tmp_path)
    add(tmp_path, "0001_a.sql", "create table a (id int); insert into a values (1);")
    return tmp_path


def add(folder: Path, name: str, sql: str) -> None:
    (folder / name).write_text(sql, encoding="utf-8")


def rows(query: str) -> list[tuple[object, ...]]:
    with connect() as conn:
        return conn.execute(query.encode()).fetchall()


def tables() -> set[object]:
    return {row[0] for row in rows("select tablename from pg_tables where schemaname = 'public'")}


@needs_db
def test_empty_db_gets_every_table_once(empty_db: None) -> None:
    assert migrate.run()[:2] == FILES
    assert {"app_settings", "document_registry", "document_versions"} <= tables()
    assert {"document_version_requests", "checkpoints", "checkpoint_writes"} <= tables()
    before = rows("select * from schema_migrations")
    assert migrate.run() == []
    assert rows("select * from schema_migrations") == before


def old_documents(*versions: str) -> None:
    """Drive 파일 ID의 고유 규칙이 생기기 전 setup()이 만든 표와 데이터."""
    with connect() as conn:
        conn.execute(
            "create table document_registry (document_id text primary key,"
            " topic_id text not null unique, category_code text not null,"
            " last_issued_version integer not null, created_at timestamptz not null default now(),"
            " retired_at timestamptz)"
        )
        conn.execute(
            "create table document_versions ("
            " document_id text not null references document_registry, version integer not null,"
            " content_sha256 text not null, status text not null,"
            " drive_file_id text, created_at timestamptz not null default now(),"
            " primary key (document_id, version))"
        )
        conn.execute("insert into document_registry values ('TIL-DOC-001', 't', 'DOC', 2)")
        for number, file_id in enumerate(versions, start=1):
            conn.execute(
                "insert into document_versions values ('TIL-DOC-001', %s, 'a', 'STORED', %s)",
                (number, file_id),
            )


@needs_db
def test_old_tables_keep_data_and_get_the_new_rule(empty_db: None) -> None:
    old_documents("file-1", "file-2")
    migrate.run()
    query = "select version, drive_file_id from document_versions order by version"
    assert rows(query) == [(1, "file-1"), (2, "file-2")]
    with pytest.raises(FatalError, match="UniqueViolation"):
        rows("update document_versions set drive_file_id = 'file-1' returning 1")


@needs_db
def test_old_duplicates_stop_the_change_without_losing_data(empty_db: None) -> None:
    old_documents("file-1", "file-1")
    with pytest.raises(FatalError, match="0002_documents.sql.*UniqueViolation"):
        migrate.run()
    assert rows("select count(*) from document_versions") == [(2,)]
    assert rows("select name from schema_migrations") == [(FILES[0],)]


@needs_db
def test_failed_file_is_undone_and_can_be_run_again(empty_db: None, folder: Path) -> None:
    add(folder, "0002_b.sql", "create table b (id int); insert into b values ('비밀값');")
    with pytest.raises(FatalError, match="0002_b.sql") as caught:
        migrate.run()
    assert "비밀값" not in str(caught.value)
    assert rows("select * from a") == [(1,)]
    assert "b" not in tables()

    add(folder, "0002_b.sql", "create table b (id int);")
    assert migrate.run() == ["0002_b.sql"]
    assert rows("select * from a") == [(1,)]


@needs_db
@pytest.mark.parametrize("change", ["edited", "removed", "inserted"])
def test_applied_files_must_not_change(empty_db: None, folder: Path, change: str) -> None:
    add(folder, "0002_b.sql", "create table b (id int);")
    migrate.run()
    if change == "edited":
        add(folder, "0002_b.sql", "create table b (id text);")
    else:
        (folder / "0002_b.sql").unlink()
    if change == "inserted":  # 다른 브랜치의 파일이 같은 번호로 먼저 들어왔다
        add(folder, "0002_other.sql", "create table other (id int);")
        add(folder, "0003_b.sql", "create table b (id int);")
    with pytest.raises(FatalError, match="0002_b.sql"):
        migrate.run()
    assert "other" not in tables()


@needs_db
def test_second_run_at_the_same_time_is_refused(empty_db: None, folder: Path) -> None:
    with open_locked("schema_migrations", ""), pytest.raises(RetryableError, match="다른 곳"):
        migrate.run()
    assert migrate.run() == ["0001_a.sql"]


@pytest.mark.parametrize("name", ["0001_b.sql", "0003_b.sql", "b.sql"])
def test_numbers_must_be_in_order(folder: Path, name: str) -> None:
    add(folder, name, "select 1")
    with pytest.raises(FatalError, match="번호"):
        migrate.run()


def test_line_endings_do_not_change_the_hash(folder: Path) -> None:
    (folder / "0001_a.sql").write_bytes(b"select 1;\n")
    unix = migrate._files()
    (folder / "0001_a.sql").write_bytes(b"select 1;\r\n")
    assert migrate._files() == unix


def test_real_files_are_numbered_in_order() -> None:
    assert [name for name, _, _ in migrate._files()][:2] == FILES
