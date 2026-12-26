"""계정과 로그인 상태를 DB에 저장한다. 회원가입은 없고 명령으로 계정을 만든다.

비밀번호는 scrypt 해시로, 로그인 토큰은 sha256 해시로만 남긴다. 사용법은 docs/login.md에 있다.
"""

import argparse
import re
import secrets
from getpass import getpass
from hashlib import scrypt, sha256
from typing import Literal, NamedTuple

from common.exceptions import FatalError

from .db import connect

Role = Literal["USER", "ADMIN"]
USER_ID = r"^[a-z0-9_-]{2,30}$"
MIN_PASSWORD, MAX_PASSWORD = 10, 128
SESSION_HOURS = 12


class User(NamedTuple):
    user_id: str
    role: Role


def _hash(password: str, salt: str) -> str:
    # OWASP가 권하는 값 가운데 메모리를 16MB만 쓰는 조합
    digest = scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=5)
    return f"{salt}${digest.hex()}"


def _token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def save(user_id: str, password: str, role: Role) -> bool:
    """계정을 만들면 True. 이미 있으면 비밀번호와 역할을 바꾸고 로그인을 모두 끊은 뒤 False."""
    if not re.fullmatch(USER_ID, user_id):
        raise FatalError("아이디는 영어 소문자, 숫자, -, _로 2~30자여야 합니다.")
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise FatalError(f"비밀번호는 {MIN_PASSWORD}~{MAX_PASSWORD}자여야 합니다.")
    hashed = _hash(password, secrets.token_hex(16))
    with connect() as conn:
        changed = conn.execute(
            "update users set password_hash = %s, role = %s where user_id = %s",
            (hashed, role, user_id),
        ).rowcount
        if changed:
            conn.execute("delete from login_sessions where user_id = %s", (user_id,))
        else:
            conn.execute(
                "insert into users (user_id, password_hash, role) values (%s, %s, %s)",
                (user_id, hashed, role),
            )
    return not changed


def login(user_id: str, password: str) -> str | None:
    """맞으면 쿠키에 넣을 토큰을, 틀리면 None을 돌려준다."""
    # shortcut: 틀린 횟수를 제한하지 않는다. 인터넷에 공개하기 전에 추가한다
    with connect() as conn:
        row = conn.execute(
            "select password_hash from users where user_id = %s", (user_id,)
        ).fetchone()
    # 없는 아이디도 똑같이 계산해, 걸린 시간으로 아이디가 있는지 알 수 없게 한다
    saved = row[0] if row else "00" * 16 + "$"
    if not secrets.compare_digest(_hash(password, saved.split("$")[0]), saved):
        return None
    token = secrets.token_urlsafe(32)
    with connect() as conn:
        conn.execute("delete from login_sessions where expires_at <= now()")
        conn.execute(
            "insert into login_sessions (token_hash, user_id, expires_at)"
            " values (%s, %s, now() + make_interval(hours => %s))",
            (_token_hash(token), user_id, SESSION_HOURS),
        )
    return token


def find(token: str) -> User | None:
    """로그인한 사람. 역할은 매번 새로 읽어 바꾸면 바로 적용된다."""
    with connect() as conn:
        row = conn.execute(
            "select user_id, role from login_sessions join users using (user_id)"
            " where token_hash = %s and expires_at > now()",
            (_token_hash(token),),
        ).fetchone()
    return User(*row) if row else None


def logout(token: str) -> None:
    with connect() as conn:
        conn.execute("delete from login_sessions where token_hash = %s", (_token_hash(token),))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="계정을 만들거나 비밀번호와 역할을 바꾼다.")
    parser.add_argument("user_id", help="로그인 아이디")
    parser.add_argument("role", choices=["USER", "ADMIN"], help="USER는 팀원, ADMIN은 팀장")
    args = parser.parse_args()
    # 명령에 적으면 터미널 기록에 남아서 따로 입력받는다
    password = getpass("비밀번호: ")
    if password != getpass("한 번 더: "):
        raise SystemExit("두 비밀번호가 다릅니다.")
    try:
        created = save(args.user_id, password, args.role)
    except FatalError as error:
        raise SystemExit(str(error)) from None
    print(f"{args.user_id}({args.role}) 계정을 {'만들었습니다' if created else '바꿨습니다'}.")
