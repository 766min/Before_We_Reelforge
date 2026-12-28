"""가입 이메일 인증. 발송에는 인증서를 검증하는 SMTP over TLS만 쓴다."""

import secrets
import smtplib
import ssl
from email.message import EmailMessage
from hashlib import sha256

from common.config import positive_int, require
from common.exceptions import RetryableError

from .db import connect


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


class Superseded(Exception):
    """보내는 사이에 새 코드가 발급됐거나 이 코드가 이미 쓰였다."""


def mail_number(code: str) -> str:
    """메일과 화면에 함께 보여 줘 여러 메일을 구분하는 번호. 이것으로 코드를 알아낼 수는 없다."""
    return digest(code)[:4].upper()


def allowed(action: str, host: str, email: str) -> bool:
    """첫 시도부터 10분간 IP와 주소별로 제한한다. 작업자들이 같은 DB를 쓴다."""
    limit = {"login": 10, "signup": 5, "mail": 3, "google": 10}[action]
    buckets = [("ip", host, limit * 3)]
    if email:
        buckets.append(("email", email.lower(), limit))
    with connect() as conn:
        conn.execute("delete from auth_limits where expires_at <= now()")
        for kind, value, maximum in buckets:
            updated = conn.execute(
                "insert into auth_limits (bucket, attempts, expires_at)"
                " values (%s, 1, now() + interval '10 minutes')"
                " on conflict (bucket) do update set attempts = auth_limits.attempts + 1"
                " where auth_limits.attempts < %s",
                (digest(f"{action}:{kind}:{value}"), maximum),
            )
            if not updated.rowcount:
                return False
    return True


def deliver(email: str, code: str) -> None:
    message = EmailMessage()
    message["From"] = require("SMTP_FROM")
    message["To"] = email
    number = mail_number(code)
    message["Subject"] = f"Reelforge 가입 이메일 확인 (메일 번호 {number})"
    message.set_content(
        f"화면에 나온 메일 번호가 {number}이면 10분 안에 다음 코드를 입력하세요.\n{code}\n"
        "번호가 다르면 이전에 요청한 메일이라 이 코드는 쓸 수 없습니다.\n"
        "직접 요청하지 않았다면 무시하세요. 누구에게도 코드를 전달하지 마세요."
    )
    try:
        with smtplib.SMTP_SSL(
            require("SMTP_HOST"),
            positive_int("SMTP_PORT", 465),
            timeout=10,
            context=ssl.create_default_context(),
        ) as server:
            server.login(require("SMTP_USER"), require("SMTP_PASSWORD"))
            server.send_message(message, to_addrs=[email])
    except (OSError, ValueError) as exc:
        raise RetryableError(f"인증 메일 발송 실패 ({type(exc).__name__})") from None


def issue(email: str) -> str:
    """코드를 메일로 보내고 메일 번호를 돌려준다."""
    code = secrets.token_hex(16)
    key, version = digest(email.lower()), digest(code)
    with connect() as conn:
        conn.execute("delete from signup_codes where expires_at <= now()")
        conn.execute(
            "insert into signup_codes (email_hash, code_hash, delivery, expires_at)"
            " values (%s, %s, 'pending', now() + interval '10 minutes')"
            " on conflict (email_hash) do update set code_hash = excluded.code_hash,"
            " delivery = excluded.delivery, expires_at = excluded.expires_at",
            (key, version),
        )

    # 저장이 확정된 뒤에만 메일을 보낸다. 응답이 유실돼도 도착한 코드는 사용할 수 있다.
    state = "unknown"
    try:
        deliver(email.lower(), code)
        state = "accepted"
    finally:
        with connect() as conn:
            # 그사이 소비되거나 새로 발급된 코드는 이전 발송의 결과로 덮지 않는다.
            current = conn.execute(
                "update signup_codes set delivery=%s where email_hash=%s and code_hash=%s",
                (state, key, version),
            ).rowcount
    if not current:
        raise Superseded
    return mail_number(code)
