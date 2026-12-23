"""DB 연결. 응답 없는 DB를 끝없이 기다리지 않는다."""

from typing import Any

import psycopg

from common.config import optional, require
from common.exceptions import FatalError, RetryableError


def connect() -> psycopg.Connection[tuple[Any, ...]]:
    """with connect() as conn: 으로 쓰면 끝날 때 저장(commit)하고 닫는다."""
    url = require("DATABASE_URL")
    timeout = int(optional("DB_CONNECT_TIMEOUT", "5"))
    try:
        return psycopg.connect(url, connect_timeout=timeout)
    except psycopg.OperationalError as error:
        # 접속 단계에서는 오류 번호가 없어 문구로 구분한다
        if "password authentication failed" in str(error):
            raise FatalError("DB 계정이나 비밀번호가 틀렸습니다.") from error
        raise RetryableError("DB 연결 실패") from error
    except psycopg.ProgrammingError:
        # 원래 문구에 주소의 비밀번호가 섞일 수 있어 끊는다
        raise FatalError("DATABASE_URL 형식이 잘못됐습니다.") from None
