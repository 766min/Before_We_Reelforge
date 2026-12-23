"""환경변수 읽기. 키는 쓸 때만 검사한다."""

import os

from dotenv import load_dotenv

from common.exceptions import FatalError

load_dotenv()


def require(key: str) -> str:
    value = os.getenv(key)
    if not value:
        raise FatalError(f".env에 {key} 값이 없습니다.")
    return value
