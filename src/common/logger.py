"""로그 설정. 키, 토큰, 비밀번호, 웹훅 주소는 ***로 가린다."""

import logging
import os
import re

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s - %(message)s"
_SECRET_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_WEBHOOK_URL")
_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]+"),
    re.compile(r"(access_token=)[^&\s]+"),
    re.compile(r"(://[^:/\s@]+:)[^\s/]+(?=@)"),
)


class MaskingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for key, value in os.environ.items():
            if key.endswith(_SECRET_SUFFIXES) and len(value) >= 8:
                text = text.replace(value, "***")
        for pattern in _PATTERNS:
            text = pattern.sub(r"\1***", text)
        return text


def setup_logging(level: int = logging.INFO) -> None:
    """프로그램 시작할 때 한 번 부른다."""
    handler = logging.StreamHandler()
    handler.setFormatter(MaskingFormatter(_FORMAT))
    logging.basicConfig(level=level, handlers=[handler], force=True)
