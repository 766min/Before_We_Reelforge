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


def optional(key: str, default: str) -> str:
    """없거나 비어 있으면 기본값을 쓴다."""
    return os.getenv(key) or default


def positive_int(key: str, default: int) -> int:
    """시간 제한처럼 1 이상이어야 하는 설정을 읽는다."""
    try:
        value = int(optional(key, str(default)))
    except ValueError:
        value = 0
    if value < 1:
        raise FatalError(f".env의 {key}는 1 이상의 정수여야 합니다.")
    return value
