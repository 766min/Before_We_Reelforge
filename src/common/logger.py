"""로그 설정. 키, 토큰, 비밀번호, 웹훅 주소, 이메일, 휴대폰 번호는 ***로 가린다."""

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from common.config import optional
from common.exceptions import FatalError

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s:%(lineno)d - %(message)s"
_MASKED_NAMES = frozenset(
    {"PGPASSWORD", "SMTP_USER", "SMTP_FROM", "INITIAL_ADMIN_EMAIL", "LANGFUSE_TRACE_POLICY"}
)
_SECRET_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_WEBHOOK_URL")
_PATTERNS = (
    # 한글은 \w라서 "는sk-"를 못 잡으므로 이 패턴의 경계만 ASCII로 본다
    re.compile(r"(?a:\b)(sk-)[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]+"),
    re.compile(r"(access_token=)[^&\s]+"),
    re.compile(r"""(["'](?:\w*token|client_secret)["']\s*:\s*["'])[^"']+"""),
    re.compile(r"(://[^:/\s@]+:)[^\s/]+(?=@)"),
)
# 도메인이 선택이라야 @ 없는 긴 입력을 한 번만 읽는다. 필수면 글자마다 다시 읽어 제곱으로 느리다
_EMAIL = re.compile(r"[\w.+-]+(@[\w-]+\.[\w.-]+)?", re.ASCII)  # re.ASCII: 한글 조사는 남긴다
_PHONE = re.compile(r"(?:\+82[- ]?0?|\b0)1\d[- ]?\d{3,4}[- ]?\d{4}\b", re.ASCII)
# DEBUG로 켰을 때 요청 내용까지 쏟아내는 라이브러리
_NOISY = ("httpcore", "httpx", "openai", "urllib3")


def _next_email(text: str, pos: int) -> re.Match[str] | None:
    return next((found for found in _EMAIL.finditer(text, pos) if found[1]), None)


def _mask_personal(text: str) -> str:
    """앞에서부터 이메일과 휴대폰 번호 중 먼저 시작하는 것을 가린다. 같은 자리면 이메일이다."""
    parts: list[str] = []
    pos = 0
    email, phone = _next_email(text, 0), _PHONE.search(text)
    while found := min((m for m in (email, phone) if m), key=re.Match.start, default=None):
        parts += text[pos : found.start()], "***"
        pos = found.end()
        if email and email.start() < pos:
            email = _next_email(text, pos)
        if phone and phone.start() < pos:
            phone = _PHONE.search(text, pos)
    return "".join(parts) + text[pos:]


def mask(text: str) -> str:
    """키, 토큰, 이메일, 휴대폰 번호를 ***로 바꾼다."""
    for key, value in os.environ.items():
        if key in _MASKED_NAMES and value:
            text = text.replace(value, "***")
        elif key.endswith(_SECRET_SUFFIXES) and len(value) >= 8:
            text = text.replace(value, "***")
    for pattern in _PATTERNS:
        text = pattern.sub(r"\1***", text)
    return _mask_personal(text)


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
