"""DB 연결. 응답 없는 DB를 끝없이 기다리지 않는다."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg

from common.config import positive_int, require
from common.exceptions import FatalError, RetryableError


@contextmanager
def connect() -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """with connect() as conn: 으로 쓰면 끝날 때 저장(commit)하고 닫는다.

    저장하는 순간 끊기면 이미 저장됐을 수도 있다. 다시 해도 겹치지 않게 쿼리를 쓴다.
    """
    url = require("DATABASE_URL")
    timeout = positive_int("DB_CONNECT_TIMEOUT", 5)
    try:
        with psycopg.connect(url, connect_timeout=timeout) as conn:
            yield conn
    # 원래 문구에 비밀번호나 저장하려던 값이 섞일 수 있어 종류만 남기고 from None으로 끊는다
    except psycopg.OperationalError as error:
        # 접속 단계에서는 오류 번호가 없어 문구로 구분한다
        if "password authentication failed" in str(error):
            raise FatalError("DB 계정이나 비밀번호가 틀렸습니다.") from None
        raise RetryableError(f"DB 연결 실패: {type(error).__name__}") from None
    except psycopg.Error as error:
        kind = type(error).__name__
        raise FatalError(f"DATABASE_URL이나 쿼리가 잘못됐습니다: {kind}") from None
