"""그래프가 멈춘 지점을 DB에 저장한다. 표는 LangGraph 공식 체크포인터가 관리한다."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import DictRow, dict_row

from common.config import positive_int, require
from common.exceptions import RetryableError
from common.run_context import for_run

from .db import failure


@contextmanager
def open_locked(name: str, busy: str) -> Iterator[psycopg.Connection[DictRow]]:
    """이름마다 한 곳에서만 여는 연결. 이미 열려 있으면 기다리지 않고 busy를 알린다."""
    query = "select pg_try_advisory_lock(hashtextextended(%s, 0)) as locked"
    url = require("DATABASE_URL")
    timeout = positive_int("DB_CONNECT_TIMEOUT", 5)
    try:
        # 단계마다 바로 저장해야 중간에 꺼져도 이어서 실행할 수 있다
        with psycopg.Connection.connect(
            url,
            connect_timeout=timeout,
            autocommit=True,
            prepare_threshold=0,
            row_factory=dict_row,
        ) as conn:
            # 잠금은 연결이 끊기면 풀리므로 프로그램이 죽어도 남지 않는다
            row = conn.execute(query, (name,)).fetchone()
            if not row or not row["locked"]:
                raise RetryableError(busy)
            yield conn
    except psycopg.Error as error:
        raise failure(error) from None


@contextmanager
def open_run(run_id: str) -> Iterator[PostgresSaver]:
    """실행 하나를 시작하거나 재개하는 동안 연다. 같은 실행을 동시에 두 번 열 수 없다."""
    with open_locked(run_id, f"이미 진행 중인 실행입니다: {run_id}") as conn, for_run(run_id):
        yield PostgresSaver(conn)
