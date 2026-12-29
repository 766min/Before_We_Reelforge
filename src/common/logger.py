"""로그 설정. 키, 토큰, 비밀번호, 웹훅 주소, 이메일, 휴대폰 번호는 ***로 가린다."""

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from common.config import optional
from common.exceptions import FatalError

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s:%(lineno)d - %(message)s"
_SECRET_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_WEBHOOK_URL")
_PATTERNS = (
    re.compile(r"\b(sk-)[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]+"),
    re.compile(r"(access_token=)[^&\s]+"),
    re.compile(r"""(["'](?:\w*token|client_secret)["']\s*:\s*["'])[^"']+"""),
    re.compile(r"(://[^:/\s@]+:)[^\s/]+(?=@)"),
)
_EMAIL_LOCAL = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.+-")
_EMAIL_DOMAIN_HEAD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_EMAIL_DOMAIN_TAIL = _EMAIL_DOMAIN_HEAD | frozenset(".")
_PHONE = re.compile(
    r"(?:\+82[- ]?0?|\b0)1\d[- ]?\d{3,4}[- ]?\d{4}\b",  # 휴대폰 번호
    re.ASCII,  # 뒤에 붙은 한글 조사까지 지우지 않는다
)
# DEBUG로 켰을 때 요청 내용까지 쏟아내는 라이브러리
_NOISY = ("httpcore", "httpx", "openai", "urllib3")


def _mask_emails(text: str) -> str:
    """이메일 주소를 선형 시간으로 ***로 바꾼다."""
    if "@" not in text:
        return text
    out: list[str] = []
    pos = 0
    n = len(text)
    while (at := text.find("@", pos)) != -1:
        start = at
        while start > pos and text[start - 1] in _EMAIL_LOCAL:
            start -= 1
        head = at + 1
        while head < n and text[head] in _EMAIL_DOMAIN_HEAD:
            head += 1
        if start < at and head > at + 1 and head < n and text[head] == ".":
            end = head + 1
            while end < n and text[end] in _EMAIL_DOMAIN_TAIL:
                end += 1
            if end > head + 1:
                out.append(text[pos:start])
                out.append("***")
                pos = end
                continue
        out.append(text[pos : at + 1])
        pos = at + 1
    out.append(text[pos:])
    return "".join(out)


def mask(text: str) -> str:
    """키, 토큰, 이메일, 휴대폰 번호를 ***로 바꾼다."""
    for key, value in os.environ.items():
        if key in {"PGPASSWORD", "SMTP_USER", "SMTP_FROM"} and value:
            text = text.replace(value, "***")
        elif key.endswith(_SECRET_SUFFIXES) and len(value) >= 8:
            text = text.replace(value, "***")
    for pattern in _PATTERNS:
        text = pattern.sub(r"\1***", text)
    return _PHONE.sub("***", _mask_emails(text))


class MaskingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return mask(super().format(record))


def setup_logging(level: str | None = None) -> None:
    """프로그램 시작할 때 한 번 부른다. LOG_FILE이 있으면 파일에도 남긴다."""
    level = (level or optional("LOG_LEVEL", "INFO")).upper()
    if level not in logging.getLevelNamesMapping():
        raise FatalError("LOG_LEVEL은 DEBUG, INFO, WARNING, ERROR 중 하나여야 합니다.")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_file = optional("LOG_FILE", "")
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        )
    for handler in handlers:
        handler.setFormatter(MaskingFormatter(_FORMAT))
    logging.basicConfig(level=level, handlers=handlers, force=True)
    for name in _NOISY:
        logging.getLogger(name).setLevel(logging.WARNING)
