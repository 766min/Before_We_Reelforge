"""DB 연결. 응답 없는 DB를 끝없이 기다리지 않는다."""

import atexit
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Condition
from typing import Any

import psycopg
from psycopg.errors import DeadlockDetected, SerializationFailure

from common.config import positive_int, require
from common.exceptions import FatalError, ManualRequiredError, RetryableError

Connection = psycopg.Connection[tuple[Any, ...]]


class _Pool:
    """프로세스당 한 설정만 보관한다. 설정을 교체하면 대여 중인 연결도 반납 시 닫는다."""

    def __init__(self) -> None:
        self.condition = Condition()
        self.idle: list[Connection] = []
        self.active = 0
        self.settings: tuple[str, int, int] | None = None
        self.generation = 0

    def close(self) -> None:
        with self.condition:
            self.generation += 1
            self.settings = None
            while self.idle:
                self.idle.pop().close()
            self.condition.notify_all()

    @contextmanager
    def borrow(self, url: str, timeout: int, limit: int) -> Iterator[Connection]:
        with self.condition:
            if not self.condition.wait_for(lambda: self.active < limit, timeout):
                raise RetryableError("DB 연결을 기다리는 시간이 지났습니다.")
            settings = (url, timeout, limit)
            if self.settings != settings:
                self.close()
                self.settings = settings
            generation = self.generation
            self.active += 1
            conn = self.idle.pop() if self.idle else None

        try:
            if conn is not None:
                try:
                    # 이전 작업의 세션 설정과 임시 표를 지우면서 끊긴 연결도 확인한다.
                    conn.execute("discard all")
                except psycopg.Error:
                    conn.close()
                    conn = None
            if conn is None:
                conn = psycopg.connect(
                    url, connect_timeout=timeout, autocommit=True, prepare_threshold=None
                )
            yield conn
        finally:
            with self.condition:
                self.active -= 1
                if conn is not None and not conn.closed:
                    if (
                        generation != self.generation
                        or conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE
                    ):
                        conn.close()
                    else:
                        self.idle.append(conn)
                self.condition.notify_all()


_pool = _Pool()
close_pool = _pool.close
atexit.register(close_pool)


@contextmanager
def connect() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """with connect() as conn: 으로 쓰면 끝날 때 저장(commit)하고 연결을 반납한다.

    저장은 끝에서 한 번만 한다. 중간에 conn.commit()을 부르면 FatalError가 난다.
    """
    url = require("DATABASE_URL")
    timeout = positive_int("DB_CONNECT_TIMEOUT", 5)
    saving = False
    try:
        limit = positive_int("DB_POOL_SIZE", 8)
        with _pool.borrow(url, timeout, limit) as conn, conn.transaction():
            yield conn
            saving = True
    # 원래 문구에 비밀번호나 저장하려던 값이 섞일 수 있어 종류만 남기고 from None으로 끊는다
    except psycopg.OperationalError as error:
        # 이 두 오류는 DB가 전부 취소했다고 알려 준 것이라 처음부터 다시 해도 된다
        undone = isinstance(error, SerializationFailure | DeadlockDetected)
        if saving and not undone:
            # 이미 저장됐을 수 있어 다시 하면 두 번 저장된다
            raise ManualRequiredError("DB에 저장됐는지 알 수 없습니다.") from None
        raise failure(error) from None
    except psycopg.Error as error:
        raise failure(error) from None


def failure(error: psycopg.Error) -> RetryableError | FatalError:
    """저장 여부가 분명한 오류를 다시 해도 되는지로 나눈다."""
    kind = type(error).__name__
    # 접속 단계에서는 오류 번호가 없어 문구로 구분한다
    if "password authentication failed" in str(error):
        return FatalError("DB 계정이나 비밀번호가 틀렸습니다.")
    if isinstance(error, psycopg.OperationalError):
        return RetryableError(f"DB 작업 실패: {kind}")
    return FatalError(f"DATABASE_URL이나 쿼리가 잘못됐습니다: {kind}")
