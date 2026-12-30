"""표를 순서대로 만들고 바꾼다. 시험용 DB는 CI에만 있다. 시험마다 빈 DB를 새로 만든다."""

import os
import re
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from adapters import learning_topics, migrate
from adapters.checkpoint import open_locked
from adapters.db import connect
from common.exceptions import FatalError, RetryableError

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
FILES = ["0001_app_settings.sql", "0002_documents.sql"]
REQUIRED = sorted(migrate.REQUIRED)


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
    monkeypatch.setattr(migrate, "REQUIRED", set())
    add(tmp_path, "0001_a.sql", "create table a (id int); insert into a values (1);")
    return tmp_path


def run_before(new: str, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """new 앞의 파일까지만 적용한다."""
    with monkeypatch.context() as patch:
        for name in REQUIRED[: REQUIRED.index(new)]:
            shutil.copy(migrate.FOLDER / name, folder)
        patch.setattr(migrate, "FOLDER", folder)
        patch.setattr(migrate, "REQUIRED", set())
        migrate.run()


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


OLD_DOCUMENTS = """
create table document_registry (
    document_id text primary key,
    topic_id text not null unique,
    category_code text not null,
    last_issued_version integer not null check (last_issued_version >= 0),
    created_at timestamptz not null default now(),
    retired_at timestamptz);
create table document_versions (
    document_id text not null references document_registry,
    version integer not null check (version >= 1),
    content_sha256 text not null,
    status text not null check (status in ('RESERVED', 'STORED')),
    drive_file_id text,
    created_at timestamptz not null default now(),
    primary key (document_id, version),
    check (status <> 'STORED' or drive_file_id is not null));
create table document_version_requests (
    operation_key text primary key,
    document_id text not null,
    version integer not null,
    created_at timestamptz not null default now(),
    foreign key (document_id, version) references document_versions);
insert into document_registry values ('TIL-DOC-001', 't', 'DOC', 2);
"""


def old_documents(*file_ids: str, ddl: str = OLD_DOCUMENTS) -> None:
    """Drive 파일 ID의 고유 규칙이 생기기 전 setup()(989b8d7)이 만든 표와 데이터."""
    with connect() as conn:
        conn.execute(ddl.encode())
        for number, file_id in enumerate(file_ids, start=1):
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
@pytest.mark.parametrize(
    ("old", "new", "shown"),
    [
        (" check (version >= 1)", "", "CHECK ((version >= 1))"),
        ("content_sha256 text not null", "content_sha256 text", "content_sha256 text not null"),
        ("drive_file_id text,", "drive_file_id text, memo text,", "document_versions.memo text"),
    ],
)
def test_old_tables_of_another_shape_are_refused(
    empty_db: None, old: str, new: str, shown: str
) -> None:
    assert old in OLD_DOCUMENTS
    old_documents("file-1", ddl=OLD_DOCUMENTS.replace(old, new))
    with pytest.raises(FatalError, match="모양이 다릅니다") as caught:
        migrate.run()
    assert shown in str(caught.value)
    assert rows("select drive_file_id from document_versions") == [("file-1",)]
    assert rows("select name from schema_migrations") == [(FILES[0],)]


@needs_db
@pytest.mark.parametrize("decisions", [["approve"], ["discard", "approve"]])
def test_answers_with_the_same_number_stop_0008(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decisions: list[str]
) -> None:
    """0007까지 적용한 DB. 번호가 같은 답이 두 건이면 어느 것도 지우지 않고 멈춘다."""
    new = "0008_saved_answers.sql"
    run_before(new, tmp_path, monkeypatch)
    with connect() as conn:
        conn.execute("insert into workflow_runs values ('r', 'r', 'PUBLISHED')")
        for decision in decisions:
            conn.execute(
                "insert into execution_events"
                " (run_id, node, status, answer_no, target, decision, actor, answered_at)"
                " values ('r', 'H02', 'SUCCEEDED', 1, 't', %s, 'u1', '2026-12-27T00:00:00Z')",
                (decision,),
            )
    unique = (
        "select pg_get_constraintdef(oid) from pg_constraint"
        " where conrelid = 'execution_events'::regclass and contype = 'u' order by 1"
    )
    applied = "select name from schema_migrations order by name"
    events = "select * from execution_events order by event_log_id"
    old_rules, old_events = rows(unique), rows(events)
    if len(decisions) == 1:
        assert migrate.run()[0] == new
        assert ("UNIQUE (run_id, answer_no)",) in rows(unique)
        assert migrate.run() == []
    else:
        with pytest.raises(FatalError, match=f"{new}.*UniqueViolation"):
            migrate.run()
        assert rows(unique) == old_rules
        assert (new,) not in rows(applied)
    assert rows(events) == old_events


@needs_db
def test_0012_keeps_accounts_and_logins(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0012_user_names.sql"
    run_before(new, tmp_path, monkeypatch)
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub, role) values"
            " ('u1', 'a@b.test', 's1', 'ADMIN'), ('u2', 'c@b.test', 's2', null)"
        )
        conn.execute("insert into login_sessions values ('t', 'u1', '2030-01-01T00:00:00Z')")
    accounts, logins = rows("select * from users"), rows("select * from login_sessions")
    assert new in migrate.run()
    assert rows("select * from users order by user_id") == [
        (*account, None, True) for account in sorted(accounts)
    ]
    assert rows("select * from login_sessions") == logins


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
@pytest.mark.parametrize("control", ["commit", "END", "rollback", "/* 저장 */ commit and chain"])
def test_file_cannot_save_halfway(empty_db: None, folder: Path, control: str) -> None:
    add(folder, "0002_b.sql", f"create table b (id int);\n{control};\nselect 1/0;")
    with pytest.raises(FatalError, match="0002_b.sql.*FeatureNotSupported"):
        migrate.run()
    assert "b" not in tables()
    assert rows("select name from schema_migrations") == [("0001_a.sql",)]


@needs_db
def test_function_body_and_quotes_are_allowed(empty_db: None, folder: Path) -> None:
    body = "create function f() returns text language plpgsql as $$ begin return 'commit;'; end; $$"
    add(folder, "0002_b.sql", body + r"; create table b (v text default '100% \n it''s');")
    migrate.run()
    assert rows("insert into b default values returning f(), v") == [("commit;", r"100% \n it's")]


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


def test_real_files_follow_the_rules() -> None:
    files = migrate._files()
    assert [name for name, _, _ in files] == REQUIRED  # 추가한 파일을 목록에도 넣었는지
    for name, _, text in files:
        # 모양이 다른 표가 이미 있어도 조용히 지나간다
        assert name in FILES or "if not exists" not in text.lower(), name


@pytest.mark.parametrize("left", [[], *([n for n in REQUIRED if n != m] for m in REQUIRED)])
def test_missing_files_stop_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: list[str]
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        pytest.fail("DB에 연결했다")

    monkeypatch.setattr(psycopg.Connection, "connect", refuse)
    for name in left:
        shutil.copy(migrate.FOLDER / name, tmp_path)
    monkeypatch.setattr(migrate, "FOLDER", tmp_path)
    with pytest.raises(FatalError, match="SQL 파일이 없습니다") as caught:
        migrate.run()
    assert all((name in str(caught.value)) == (name not in left) for name in REQUIRED)


@needs_db
def test_0013_expires_only_password_sessions(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0013_auth_limits.sql"
    run_before(new, tmp_path, monkeypatch)
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub, password_hash) values"
            " ('g', 'g@a.test', 'sub', null), ('p', 'p@a.test', null, 'dummy')"
        )
        conn.execute("insert into login_sessions values ('a', 'g', now()), ('b', 'p', now())")
        conn.execute("update users set name='team', role='ADMIN' where user_id='p'")
    assert new in migrate.run()
    assert rows("select name, role from users where user_id='p'") == [("team", "ADMIN")]
    assert rows("select user_id from login_sessions") == [("g",)]
    assert rows("select user_id, email_verified from users order by user_id") == [
        ("g", True),
        ("p", False),
    ]


@needs_db
def test_0013_stops_before_invalidating_unsupported_accounts(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_before("0013_auth_limits.sql", tmp_path, monkeypatch)
    with connect() as conn:
        conn.execute(
            "insert into users (user_id,email,password_hash) values ('p','a,b@a.test','dummy')"
        )
        conn.execute("insert into login_sessions values ('t','p',now())")
    with pytest.raises(FatalError, match="0013"):
        migrate.run()
    assert rows("select user_id from login_sessions") == [("p",)]
    assert "signup_codes" not in tables()


@needs_db
def test_0014_keeps_existing_uploads(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0014_upload_revises.sql"
    run_before(new, tmp_path, monkeypatch)
    digest = "0" * 64
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values ('p', 'p@a.test', 'sub')"
        )
        conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " source_namespace, source_id, revision, sha256, uploaded_by)"
            " values ('u1', 1, 'a.md', 'PENDING', 'UNKNOWN', 'upload', 'S01', 'r1', %s, 'p')",
            (digest,),
        )
        conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " original_upload_id, original_file_number, sha256, uploaded_by)"
            " values ('u2', 1, 'a-dup.md', 'PENDING', 'UNKNOWN', 'u1', 1, %s, 'p')",
            (digest,),
        )
    before = rows("select * from uploaded_files order by upload_id, file_number")
    assert new in migrate.run()
    assert rows("select * from uploaded_files order by upload_id, file_number") == [
        (*row, None, None, None) for row in before
    ]


@needs_db
def test_0015_keeps_existing_uploads_unlinked(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0015_learning_topics.sql"
    run_before(new, tmp_path, monkeypatch)
    digest = "0" * 64
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values ('p', 'p@a.test', 'sub')"
        )
        conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " sharing_decided_by, sharing_decided_at,"
            " source_namespace, source_id, revision, sha256, drive_file_id, uploaded_by)"
            " values ('u1', 1, 'a.md', 'SAVED', 'ALLOWED', 'p', now(),"
            " 'upload', 'S01', 'r1', %s, 'file-1', 'p')",
            (digest,),
        )
    before = rows("select * from uploaded_files order by upload_id, file_number")
    assert new in migrate.run()
    assert {"learning_topics", "learning_topic_changes"} <= tables()
    assert rows("select * from uploaded_files order by upload_id, file_number") == [
        (*row, None, None) for row in before
    ]
    assert rows("select topic_id from uploaded_files") == [(None,)]


@needs_db
def test_0016_keeps_existing_uploads_and_creates_discoveries(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0016_topic_discovery.sql"
    run_before(new, tmp_path, monkeypatch)
    digest = "0" * 64
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values ('p', 'p@a.test', 'sub')"
        )
        conn.execute(
            "insert into learning_topics (topic_id, question, category)"
            " values ('topic-1', '질문', 'docker')"
        )
        conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " sharing_decided_by, sharing_decided_at,"
            " source_namespace, source_id, revision, sha256, drive_file_id, uploaded_by, topic_id)"
            " values ('u1', 1, 'a.md', 'SAVED', 'ALLOWED', 'p', now(),"
            " 'upload', 'S01', 'r1', %s, 'file-1', 'p', 'topic-1')",
            (digest,),
        )
    before = rows("select * from uploaded_files order by upload_id, file_number")
    shutil.copy(migrate.FOLDER / new, tmp_path)
    monkeypatch.setattr(migrate, "FOLDER", tmp_path)
    monkeypatch.setattr(migrate, "REQUIRED", set())
    assert migrate.run() == [new]
    assert {"learning_topic_discoveries", "learning_topic_runs"} <= tables()
    assert rows("select * from uploaded_files order by upload_id, file_number") == [
        (*row, None) for row in before
    ]
    assert rows("select deleted_at from uploaded_files") == [(None,)]
    with connect() as conn:
        conn.execute("insert into learning_topic_discoveries (topic_id) values ('topic-1')")
    assert rows("select topic_id, completed_change_id from learning_topic_discoveries") == [
        ("topic-1", 0)
    ]


@needs_db
def test_0020_allows_cancelled_status_and_preserves_rows(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0020_publication_cancelled.sql"
    run_before(new, tmp_path, monkeypatch)
    digest = "0" * 64
    with connect() as conn:
        conn.execute("insert into workflow_runs values ('run-1', 'run-1', 'PUBLISHING')")
        conn.execute(
            "insert into users (user_id, email, google_sub) values ('u1', 'u@a.test', 's')"
        )
        conn.execute(
            "insert into storyboard_candidates (candidate_id, run_id, speaker_id)"
            " values ('c1', 'run-1', 'minji')"
        )
        conn.execute(
            "insert into storyboard_versions (candidate_id, version, content_sha256, status,"
            " til_version) values ('c1', 1, %s, 'RESERVED', 'til@1')",
            (digest,),
        )
        conn.execute(
            "insert into videos"
            " (video_id, version, run_id, candidate_id, candidate_version, sha256)"
            " values ('v1', 1, 'run-1', 'c1', 1, %s)",
            (digest,),
        )
        conn.execute(
            "insert into review_records (run_id, review_round, video_id, video_version, decision,"
            " reviewer_id, reviewed_at, caption, channel_id, publish_at, approval_digest)"
            " values ('run-1', 1, 'v1', 1, 'approve', 'u1', '2026-12-28T00:00:00Z',"
            " 'cap', 'ch', '2099-01-01T00:00:00Z', %s)",
            (digest,),
        )
        conn.execute(
            "insert into publications"
            " (run_id, review_round, approval_digest, status, buffer_post_id)"
            " values ('run-1', 1, %s, 'SCHEDULED', 'post-1')",
            (digest,),
        )

    with pytest.raises(FatalError, match="CheckViolation"), connect() as conn:
        conn.execute("update publications set status = 'CANCELLED' where run_id = 'run-1'")

    before = rows("select * from publications")
    shutil.copy(migrate.FOLDER / new, tmp_path)
    monkeypatch.setattr(migrate, "FOLDER", tmp_path)
    monkeypatch.setattr(migrate, "REQUIRED", set())
    assert migrate.run() == [new]
    assert rows("select * from publications") == before

    with connect() as conn:
        conn.execute("update publications set status = 'CANCELLED' where run_id = 'run-1'")
    assert rows("select status, buffer_post_id from publications where run_id = 'run-1'") == [
        ("CANCELLED", "post-1")
    ]
    with pytest.raises(FatalError, match="CheckViolation"), connect() as conn:
        conn.execute("update publications set status = 'BOGUS' where run_id = 'run-1'")
    with pytest.raises(FatalError, match="CheckViolation"), connect() as conn:
        conn.execute(
            "update publications set published_at = '2099-01-01T00:00:00Z' where run_id = 'run-1'"
        )
    assert migrate.run() == []


def test_0021_sql_avoids_if_not_exists_and_transaction_control() -> None:
    text = (migrate.FOLDER / "0021_category_topics.sql").read_text(encoding="utf-8").lower()
    assert "if not exists" not in text
    assert not re.search(r"\b(commit|rollback)\b", text)
    assert not re.search(r"(?m)^\s*begin\s*;", text)
    assert not re.search(r"\bcreate\s+index\s+concurrently\b", text)
    assert "do $guard$" in text


@needs_db
def test_0021_unifies_topics_to_categories(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = "0021_category_topics.sql"
    run_before(new, tmp_path, monkeypatch)
    digest = "0" * 64
    t_old = datetime(2026, 12, 20, tzinfo=UTC)
    t_mid = datetime(2026, 12, 22, tzinfo=UTC)
    t_rag = datetime(2026, 12, 21, tzinfo=UTC)
    t_new = datetime(2026, 12, 25, tzinfo=UTC)
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values ('u1', 'u@a.test', 's')"
        )
        for topic_id, question, category in [
            ("topic-1", "도커 질문 1", "docker"),
            ("topic-2", "도커 질문 2", "docker"),
            ("topic-3", "래그 질문", "rag"),
            ("topic-4", "빈 질문", "testing"),
            ("topic-5", "미완료 n8n 질문", "n8n"),
            ("docker", "기존 도커 질문", "docker"),
        ]:
            conn.execute(
                "insert into learning_topics (topic_id, question, category) values (%s, %s, %s)",
                (topic_id, question, category),
            )
        for upload_id, source_id, sha, maybe_topic_id in [
            ("u1", "S01", "1" * 64, "topic-1"),
            ("u2", "S02", "2" * 64, "topic-2"),
            ("u3", "S03", "3" * 64, "topic-3"),
            ("u4", "S04", "4" * 64, None),
            ("u5", "S05", "5" * 64, "topic-5"),
        ]:
            conn.execute(
                "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
                " source_namespace, source_id, revision, sha256, uploaded_by, topic_id)"
                " values (%s, 1, 'a.md', 'PENDING', 'UNKNOWN', 'upload', %s, 'r1', %s, 'u1', %s)",
                (upload_id, source_id, sha, maybe_topic_id),
            )
        change_ids: dict[str, int] = {}
        for tid in ("topic-1", "topic-2", "topic-3", "topic-4", "topic-5", "docker"):
            row = conn.execute(
                "insert into learning_topic_changes (topic_id) values (%s) returning change_id",
                (tid,),
            ).fetchone()
            assert row is not None
            change_ids[tid] = int(row[0])
        for run_id, status in [
            ("run-1", "PUBLISHED"),
            ("run-2", "DISCARDED"),
            ("run-3", "COMPENSATED"),
        ]:
            conn.execute(
                "insert into workflow_runs (run_id, thread_id, status) values (%s, %s, %s)",
                (run_id, run_id, status),
            )
        for run_id, topic_id, dedup_key in [
            ("run-1", "topic-1", digest),
            ("run-2", "topic-2", "1" * 64),
            ("run-3", "topic-3", "2" * 64),
        ]:
            conn.execute(
                "insert into learning_topic_runs (run_id, topic_id, dedup_key) values (%s, %s, %s)",
                (run_id, topic_id, dedup_key),
            )
        # docker의 completed_change_id는 topic-2보다 낮고 updated_at은 가장 최신이다
        for topic_id, completed_change_id, updated_at in [
            ("topic-1", change_ids["topic-1"], t_old),
            ("topic-2", change_ids["docker"], t_mid),
            ("docker", change_ids["topic-2"], t_new),
            ("topic-3", change_ids["topic-3"], t_rag),
        ]:
            conn.execute(
                "insert into learning_topic_discoveries"
                " (topic_id, completed_change_id, updated_at) values (%s, %s, %s)",
                (topic_id, completed_change_id, updated_at),
            )

    assert migrate.run()[0] == new
    assert migrate.run() == []
    assert "learning_topic_pending_splits" in tables()

    # 8개 고정 대주제만 남고 topic_id = category이며 기존 docker 질문은 보존된다
    topic_rows = rows("select topic_id, question, category from learning_topics order by topic_id")
    assert len(topic_rows) == len(learning_topics.CATEGORIES)
    assert {row[0] for row in topic_rows} == set(learning_topics.CATEGORIES)
    assert all(row[0] == row[2] for row in topic_rows)
    assert all(row[1] is None for row in topic_rows if row[0] != "docker")
    assert ("docker", "기존 도커 질문", "docker") in topic_rows

    # question 컬럼은 nullable이고 topic_id <> category 제약이 걸려 있다
    assert rows(
        "select is_nullable from information_schema.columns"
        " where table_name = 'learning_topics' and column_name = 'question'"
    ) == [("YES",)]
    with pytest.raises(FatalError, match="CheckViolation"), connect() as conn:
        conn.execute(
            "insert into learning_topics (topic_id, question, category)"
            " values ('topic-99', null, 'docker')"
        )

    # 업로드/실행은 대주제로 병합되고 NULL은 유지된다
    assert rows("select upload_id, topic_id from uploaded_files order by upload_id") == [
        ("u1", "docker"),
        ("u2", "docker"),
        ("u3", "rag"),
        ("u4", None),
        ("u5", "n8n"),
    ]
    assert rows("select run_id, topic_id from learning_topic_runs order by run_id") == [
        ("run-1", "docker"),
        ("run-2", "docker"),
        ("run-3", "rag"),
    ]

    # discovery는 completed_change_id와 updated_at 각각 greatest로 병합된다
    assert rows(
        "select topic_id, completed_change_id, updated_at"
        " from learning_topic_discoveries order by topic_id"
    ) == [
        ("docker", change_ids["docker"], t_new),
        ("rag", change_ids["topic-3"], t_rag),
    ]

    # 기존 변경 행은 대주제로 옮겨지고, 병합된 docker와 미완료 n8n만 새 변경 행이 1건씩 추가된다
    # 단일 완료 주제인 rag는 불필요한 재실행을 유발하지 않도록 새 변경 행을 만들지 않는다
    max_before = max(change_ids.values())
    assert rows(
        "select change_id, topic_id from learning_topic_changes"
        f" where change_id <= {max_before} order by change_id"
    ) == [
        (change_ids["topic-1"], "docker"),
        (change_ids["topic-2"], "docker"),
        (change_ids["topic-3"], "rag"),
        (change_ids["topic-4"], "testing"),
        (change_ids["topic-5"], "n8n"),
        (change_ids["docker"], "docker"),
    ]
    fresh = rows(
        "select change_id, topic_id from learning_topic_changes"
        f" where change_id > {max_before} order by change_id"
    )
    assert [row[1] for row in fresh] == ["docker", "n8n"]
    assert all(int(str(row[0])) > change_ids["docker"] for row in fresh)


@needs_db
def test_0021_blocks_unfinished_legacy_runs_until_resolved(
    empty_db: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from typing import Any

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from test_til_pipeline import (  # type: ignore[import-not-found]
        APPROVED,
        AUTHOR_DEST,
        DRAFTS_FOLDER,
        EVAL_DEST,
        MemoryFiles,
        ScriptedLLM,
        _default_evaluator,
        _draft_payload,
    )

    from adapters import uploads, users
    from reelforge import auth, runs
    from reelforge.adoption_view import adoption_view_router
    from reelforge.intake_node import make_dedup_key
    from reelforge.pipeline import _evidence, til_build
    from reelforge.til_pipeline import ModelBinding, build_til_nodes
    from reelforge.topic_discovery import DiscoveryResult, discover_topics

    def record_pre_0021_completion(topic_id: str, change_id: int) -> None:
        with connect() as conn:
            conn.execute(
                "insert into learning_topic_discoveries"
                " (topic_id, completed_change_id, updated_at)"
                " values (%s, %s, now())"
                " on conflict (topic_id) do update"
                " set completed_change_id = greatest("
                "     learning_topic_discoveries.completed_change_id,"
                "     excluded.completed_change_id"
                " ),"
                " updated_at = now()",
                (topic_id, change_id),
            )

    new = "0021_category_topics.sql"
    run_before(new, tmp_path, monkeypatch)
    # 아래에서 지금 코드가 승인 기록을 읽어 0024의 컬럼만 먼저 만든다
    later = (migrate.FOLDER / "0024_publication_time.sql").read_text(encoding="utf-8")
    with connect() as conn:
        conn.execute(later.encode())

    # 0021 적용 전 실행을 현재 P01로 만들기 위해 문서 발급 원장만 맞춘다.
    with connect() as conn:
        conn.execute((migrate.FOLDER / "0023_document_identity.sql").read_text(encoding="utf-8"))

    class Quiet:
        def send(self, text: str) -> None:
            pass

    admin = users.User("admin-1", "admin@a.test", "ADMIN", verify_code=None, name="관리자")
    files = MemoryFiles()
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub, role, name)"
            " values ('admin-1', 'admin@a.test', 'sub-admin', 'ADMIN', '관리자')"
        )
        conn.execute(
            "insert into learning_topics (topic_id, question, category)"
            " values ('topic-1', '도커 질문', 'docker'), ('topic-2', '래그 질문', 'rag')"
        )
        body1 = "# 도커\n\n볼륨 수명\nnamed volume은 남는다.\n".encode()
        body2 = "# 래그\n\n청크 크기\n문맥을 유지한다.\n".encode()
        (s1,) = conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " sharing_decided_by, sharing_decided_at,"
            " source_namespace, source_id, revision, sha256, drive_file_id, uploaded_by, topic_id)"
            " values ('u1', 1, 'd.md', 'SAVED', 'ALLOWED', 'admin-1', now(),"
            " 'upload', 'S01', 'r1', %s, 'drive-1', 'admin-1', 'topic-1')"
            " returning source_namespace, source_id, revision, sha256",
            (uploads.NewFile("d.md", body1, "ALLOWED").sha256,),
        ).fetchall()
        (s2,) = conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " sharing_decided_by, sharing_decided_at,"
            " source_namespace, source_id, revision, sha256, drive_file_id, uploaded_by, topic_id)"
            " values ('u2', 1, 'r.md', 'SAVED', 'ALLOWED', 'admin-1', now(),"
            " 'upload', 'S02', 'r1', %s, 'drive-2', 'admin-1', 'topic-2')"
            " returning source_namespace, source_id, revision, sha256",
            (uploads.NewFile("r.md", body2, "ALLOWED").sha256,),
        ).fetchall()
        files.raw_tils["drive-1"] = (body1.decode("utf-8"), s1[3])
        files.raw_tils["drive-2"] = (body2.decode("utf-8"), s2[3])
        c1_row = conn.execute(
            "insert into learning_topic_changes (topic_id) values ('topic-1') returning change_id"
        ).fetchone()
        c2_row = conn.execute(
            "insert into learning_topic_changes (topic_id) values ('topic-2') returning change_id"
        ).fetchone()
        assert c1_row is not None and c2_row is not None
        c1, c2 = int(c1_row[0]), int(c2_row[0])

    attempts = {"fail_once": True}

    def eval_reply(prompt: str) -> str:
        if "청크 크기" in prompt and attempts["fail_once"]:
            attempts["fail_once"] = False
            raise RetryableError("임시 평가 실패")
        return str(_default_evaluator(prompt))

    author = ScriptedLLM(lambda _: json.dumps(_draft_payload(), ensure_ascii=False))
    evaluator = ScriptedLLM(eval_reply)
    topic_categories = {"topic-1": "docker", "topic-2": "rag"}
    til = build_til_nodes(
        files=files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=topic_categories.__getitem__,
        author=ModelBinding(author, "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(evaluator, "sol", *EVAL_DEST),
        approved_destinations=APPROVED,
    )
    build = til_build(til, config_rev="cfg-0021", compare_originals=False)

    ref1 = f"{s1[0]}/{s1[1]}@{s1[2]}"
    ref2 = f"{s2[0]}/{s2[1]}@{s2[2]}"
    key1 = make_dedup_key("topic-1", [ref1], "cfg-0021")
    key2 = make_dedup_key("topic-2", [ref2], "cfg-0021")
    h00_id = key1[:32]
    failed_id = key2[:32]
    with connect() as conn:
        conn.execute(
            "insert into learning_topic_runs (run_id, topic_id, dedup_key)"
            " values (%s, 'topic-1', %s), (%s, 'topic-2', %s)",
            (h00_id, key1, failed_id, key2),
        )

    h00_snap = runs.start(
        {
            "run_id": h00_id,
            "dedup_key": key1,
            "config_rev": "cfg-0021",
            "topic_id": "topic-1",
            "source_refs": [ref1],
        },
        build,
        Quiet(),
    )
    assert h00_snap.interrupts[0].value["stage"] == "H00"

    with pytest.raises(RetryableError, match="임시 평가 실패"):
        runs.start(
            {
                "run_id": failed_id,
                "dedup_key": key2,
                "config_rev": "cfg-0021",
                "topic_id": "topic-2",
                "source_refs": [ref2],
            },
            build,
            Quiet(),
        )

    # 1) H00 대기·재개 가능한 FAILED 실행이 남아 있으면 0021이 데이터를 건드리지 않고 막는다
    shutil.copy(migrate.FOLDER / new, tmp_path)
    monkeypatch.setattr(migrate, "FOLDER", tmp_path)
    monkeypatch.setattr(migrate, "REQUIRED", set())
    with pytest.raises(FatalError, match="RaiseException"):
        migrate.run()
    assert rows("select upload_id, topic_id from uploaded_files order by upload_id") == [
        ("u1", "topic-1"),
        ("u2", "topic-2"),
    ]

    # 2) 차단된 상태에서 기존 H00 본문을 그대로 열어(200) 명시적으로 반려(DISCARDED)할 수 있다
    app = FastAPI()
    app.include_router(
        adoption_view_router(build, _evidence(til, compare_originals=False), til.load)
    )
    monkeypatch.setattr(users, "find", {"token": admin}.get)
    view = TestClient(app, cookies={auth.COOKIE: "token"})
    texts = view.get(f"/admin/til-adoptions/{h00_id}/texts")
    assert texts.status_code == 200
    assert texts.json()["request_id"] == h00_snap.interrupts[0].value["request_id"]

    reject1: dict[str, Any] = {
        "request_id": h00_snap.interrupts[0].value["request_id"],
        "decision": "reject",
        "reviewer_id": "admin-1",
        "role": "ADMIN",
        "feedback": "전환 전 종료",
    }
    runs.answer(h00_id, reject1, build, Quiet())
    record_pre_0021_completion("topic-1", c1)

    # 3) 재개 가능한 FAILED 실행이 남아 있으므로 아직 0021은 막혀 있다
    with pytest.raises(FatalError, match="RaiseException"):
        migrate.run()

    # 4) FAILED 실행을 재개해 H00에서 명시적으로 종료하면 0021이 통과한다
    resumed = runs.proceed(failed_id, build, Quiet())
    assert resumed.interrupts[0].value["stage"] == "H00"
    reject2: dict[str, Any] = {
        "request_id": resumed.interrupts[0].value["request_id"],
        "decision": "reject",
        "reviewer_id": "admin-1",
        "role": "ADMIN",
        "feedback": "전환 전 종료",
    }
    runs.answer(failed_id, reject2, build, Quiet())
    record_pre_0021_completion("topic-2", c2)

    assert migrate.run() == [new]
    assert rows("select upload_id, topic_id from uploaded_files order by upload_id") == [
        ("u1", "docker"),
        ("u2", "rag"),
    ]
    # 단일 완료 주제들은 전환 후 불필요한 중복 실행을 만들지 않는다
    assert discover_topics() == DiscoveryResult((), ())
