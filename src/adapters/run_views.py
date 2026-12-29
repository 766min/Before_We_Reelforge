"""실행을 멈추거나 바꾸지 않고 읽기만 한다. 재개할 때는 checkpoint.open_run을 쓴다."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import make_conninfo

from common.config import positive_int, require

from .db import connect, failure


@contextmanager
def open_to_read() -> Iterator[PostgresSaver]:
    """실행의 잠금을 잡지 않는다. 잡으면 보는 동안 다른 사람의 답이 거절된다."""
    timeout = positive_int("DB_CONNECT_TIMEOUT", 5)
    try:
        url = make_conninfo(require("DATABASE_URL"), connect_timeout=timeout)
        with PostgresSaver.from_conn_string(url) as saver:
            yield saver
    except psycopg.Error as error:
        raise failure(error) from None


def is_working(run_id: str) -> bool:
    """누가 지금 실행을 돌리고 있는가. checkpoint.open_locked가 잡는 잠금이 있는지만 본다."""
    with connect() as conn:
        row = conn.execute(
            "select exists (select 1 from pg_locks where locktype = 'advisory' and objsubid = 1"
            " and granted and database = (select oid from pg_database"
            " where datname = current_database())"
            " and (classid::bigint << 32 | objid::bigint) = hashtextextended(%s, 0))",
            (run_id,),
        ).fetchone()
    return bool(row and row[0])


def with_status(status: str) -> list[str]:
    """이 상태로 남은 실행의 ID. 오래 기다린 것부터다."""
    with connect() as conn:
        rows = conn.execute(
            "select run_id from workflow_runs where status = %s order by updated_at, run_id",
            (status,),
        ).fetchall()
    return [row[0] for row in rows]
