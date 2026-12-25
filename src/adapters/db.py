"""DB 연결. 응답 없는 DB를 끝없이 기다리지 않는다."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.errors import DeadlockDetected, SerializationFailure

from common.config import positive_int, require
from common.exceptions import FatalError, ManualRequiredError, RetryableError


@contextmanager
def connect() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """with connect() as conn: 으로 쓰면 끝날 때 저장(commit)하고 닫는다.

    저장은 끝에서 한 번만 한다. 중간에 conn.commit()을 부르면 FatalError가 난다.
    """
    url = require("DATABASE_URL")
    timeout = positive_int("DB_CONNECT_TIMEOUT", 5)
    saving = False
    try:
        with psycopg.connect(url, connect_timeout=timeout) as conn, conn.transaction():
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
