"""그래프가 멈춘 지점을 DB에 저장한다. 표는 LangGraph 공식 체크포인터가 관리한다."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import DictRow, dict_row

from common.config import positive_int, require
from common.exceptions import RetryableError

from .db import failure


@contextmanager
def _connect() -> Iterator[psycopg.Connection[DictRow]]:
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
            yield conn
    except psycopg.Error as error:
        raise failure(error) from None


def setup() -> None:
    """표를 만들거나 새 버전에 맞춘다. 배포할 때 한 번만 실행한다."""
    with _connect() as conn:
        PostgresSaver(conn).setup()


@contextmanager
def open_run(run_id: str) -> Iterator[PostgresSaver]:
    """실행 하나를 시작하거나 재개하는 동안 연다. 같은 실행을 동시에 두 번 열 수 없다."""
    query = "select pg_try_advisory_lock(hashtextextended(%s, 0)) as locked"
    with _connect() as conn:
        # 잠금은 연결이 끊기면 풀리므로 프로그램이 죽어도 남지 않는다
        row = conn.execute(query, (run_id,)).fetchone()
        if not row or not row["locked"]:
            raise RetryableError(f"이미 진행 중인 실행입니다: {run_id}")
        yield PostgresSaver(conn)


if __name__ == "__main__":
    setup()
    print("체크포인트 표 준비 완료")
