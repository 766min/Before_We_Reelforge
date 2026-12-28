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
    message["Subject"] = "Reelforge 가입 이메일 확인"
    message.set_content(
        f"가입 화면에 10분 안에 다음 코드를 입력하세요.\n{code}\n"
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


def issue(email: str) -> None:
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
            conn.execute(
                "update signup_codes set delivery=%s where email_hash=%s and code_hash=%s",
                (state, key, version),
            )
