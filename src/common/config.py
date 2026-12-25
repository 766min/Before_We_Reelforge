"""환경변수 읽기. 키는 쓸 때만 검사한다."""

import os
from urllib.parse import urlsplit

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


def langfuse_base_url() -> str:
    """키를 암호화하지 않고 보내지 않도록 https만 받는다. 내 컴퓨터의 가짜 서버만 http를 쓴다."""
    url = require("LANGFUSE_BASE_URL")
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port  # 포트가 숫자가 아니면 ValueError
    except ValueError:
        host = None
    local = host in ("localhost", "127.0.0.1", "::1")
    if not host or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise FatalError("LANGFUSE_BASE_URL은 https://로 시작하는 주소여야 합니다.")
    return url
