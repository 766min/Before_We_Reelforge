"""DB의 표를 만들고 바꾼다. 표를 추가하는 방법은 docs/database.md에 있다."""

from hashlib import sha256
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.rows import DictRow

from common.exceptions import FatalError

from .checkpoint import open_locked
from .db import failure
from .settings import LOCK_TIMEOUT

FOLDER = Path(__file__).parent / "migrations"
# 배포에서 빠지면 표 없이도 성공으로 보인다. SQL 파일을 추가하면 여기에도 넣는다
REQUIRED = {
    "0001_app_settings.sql",
    "0002_documents.sql",
    "0003_external_resources.sql",
    "0004_storyboards.sql",
    "0005_til_adoptions.sql",
    "0006_users.sql",
    "0007_workflow_runs.sql",
    "0008_saved_answers.sql",
    "0009_uploads.sql",
    "0010_til_evaluations.sql",
    "0011_videos.sql",
    "0012_user_names.sql",
    "0013_auth_limits.sql",
    "0014_upload_revises.sql",
    "0015_learning_topics.sql",
    "0016_topic_discovery.sql",
    "0017_storyboard_evaluation_dispatch.sql",
    "0018_recovery_verification.sql",
    "0019_original_comparisons.sql",
    "0020_publication_cancelled.sql",
    "0021_category_topics.sql",
    "0022_booking_changes.sql",
    "0023_document_identity.sql",
    "0024_publication_time.sql",
    "0025_publication_retries.sql",
}

# 지금 스키마에 있는 표의 컬럼과 제약. 저장된 데이터는 읽지 않는다
SHAPE = """
select c.relname as "table", c.relname || '.' || a.attname || ' '
    || format_type(a.atttypid, a.atttypmod)
    || case when a.attnotnull then ' not null' else '' end
    || coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '') as part
from pg_class c
join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
left join pg_attrdef d on d.adrelid = c.oid and d.adnum = a.attnum
where c.relnamespace = current_schema()::text::regnamespace and c.relkind = 'r'
union
select c.relname, c.relname || ' ' || pg_get_constraintdef(k.oid)
from pg_class c join pg_constraint k on k.conrelid = c.oid
where c.relnamespace = current_schema()::text::regnamespace
"""


def run() -> list[str]:
    """아직 적용하지 않은 파일을 번호 순서대로 적용하고 그 이름을 돌려준다. 다시 실행해도 된다.

    파일마다 따로 저장한다. 하나가 실패하면 그 파일만 취소되고 앞의 파일은 남는다.
    """
    files = _files()
    done = []
    with open_locked("schema_migrations", "다른 곳에서 표를 만드는 중입니다.") as conn:
        conn.execute(
            "create table if not exists schema_migrations ("
            " name text primary key,"
            " sha256 text not null,"
            " applied_at timestamptz not null default now())"
        )
        applied = conn.execute(
            "select name, sha256 from schema_migrations order by name"
        ).fetchall()
        for index, row in enumerate(applied):
            if index >= len(files) or (row["name"], row["sha256"]) != files[index][:2]:
                name = row["name"]
                raise FatalError(
                    f"DB에 적용한 파일과 지금 파일이 다릅니다: {name}. docs/database.md를 보세요."
                )
        for name, digest, text in files[len(applied) :]:
            try:
                with conn.transaction():
                    conn.execute(LOCK_TIMEOUT)
                    if "if not exists" in text.lower():
                        _apply_to_old_tables(conn, name, text)
                    else:
                        _execute(conn, text)
                    conn.execute(
                        "insert into schema_migrations (name, sha256) values (%s, %s)",
                        (name, digest),
                    )
            except psycopg.Error as error:
                kind = failure(error)
                raise type(kind)(f"{name}을 적용하지 못했습니다. {kind}") from None
            done.append(name)
        # LangGraph의 표는 라이브러리가 버전을 따로 관리하고, 트랜잭션 안에서는 만들 수 없다
        PostgresSaver(conn).setup()
    return done


def _execute(conn: psycopg.Connection[DictRow], text: str) -> None:
    """파일 하나를 실행한다. PL/pgSQL의 execute는 commit 같은 문장을 거절한다.

    파일 중간에 저장되면 실패했을 때 파일 전체를 취소할 수 없다.
    """
    body = "begin execute " + sql.Literal(text).as_string(conn) + "; end"
    conn.execute(sql.SQL("do {}").format(sql.Literal(body)))


def _apply_to_old_tables(conn: psycopg.Connection[DictRow], name: str, text: str) -> None:
    """이미 있는 표를 그대로 쓰는 파일을 적용한다. 새로 만든 표와 모양이 다르면 멈춘다."""
    conn.execute("create schema migration_check")
    conn.execute("set local search_path to migration_check")
    _execute(conn, text)
    expected = conn.execute(SHAPE).fetchall()
    conn.execute("drop schema migration_check cascade")
    conn.execute("set local search_path to default")

    _execute(conn, text)
    names = {row["table"] for row in expected}
    wanted = {row["part"] for row in expected}
    actual = {row["part"] for row in conn.execute(SHAPE).fetchall() if row["table"] in names}
    if actual != wanted:
        raise FatalError(
            f"{name}을 적용하지 못했습니다. 이미 있는 표의 모양이 다릅니다."
            f" 없는 것: {sorted(wanted - actual)}, 더 있는 것: {sorted(actual - wanted)}"
        )


def _files() -> list[tuple[str, str, str]]:
    """(이름, 해시, SQL). 번호가 0001부터 빠짐없이 하나씩 있어야 한다."""
    paths = sorted(FOLDER.glob("*.sql"))
    if missing := REQUIRED - {path.name for path in paths}:
        raise FatalError(f"SQL 파일이 없습니다. 배포한 파일을 확인하세요: {sorted(missing)}")
    files = []
    for number, path in enumerate(paths, start=1):
        if not path.name.startswith(f"{number:04d}_"):
            raise FatalError(f"파일 번호가 겹치거나 빠졌습니다: {path.name}")
        # read_text가 줄바꿈을 맞춰 줘서 Windows와 컨테이너에서 해시가 같다
        text = path.read_text(encoding="utf-8")
        files.append((path.name, sha256(text.encode()).hexdigest(), text))
    return files


if __name__ == "__main__":
    names = run()
    print(f"DB 준비 완료. 새로 적용한 파일: {', '.join(names) or '없음'}")
