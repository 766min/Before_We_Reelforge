"""계정과 로그인 상태를 DB에 저장한다. 가입한 사람은 관리자가 역할을 정해 줘야 쓸 수 있다.

비밀번호는 scrypt 해시로, 로그인 토큰은 sha256 해시로만 남긴다. 사용법은 docs/login.md에 있다.
"""

import argparse
import re
import secrets
from getpass import getpass
from hashlib import scrypt, sha256
from typing import Any, Literal, NamedTuple
from unicodedata import normalize

from psycopg.errors import UniqueViolation

from common.config import optional
from common.exceptions import FatalError

from .db import connect
from .signup_mail import digest

Role = Literal["USER", "ADMIN"]
# 0013의 기존 계정 검사와 동일한 단일 주소 형식. 점으로 구분되는 구간은 겹치지 않는다.
EMAIL = (
    r"^[A-Za-z0-9_!#$%&'*+/=?^{}|~-]+(?:[.][A-Za-z0-9_!#$%&'*+/=?^{}|~-]+)*"
    r"@[A-Za-z0-9-]+(?:[.][A-Za-z0-9-]+)+$"
)
MIN_PASSWORD, MAX_PASSWORD = 10, 128
MIN_NAME, MAX_NAME = 2, 20
EMAIL_LIKE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
SESSION_HOURS = 12


class User(NamedTuple):
    user_id: str
    email: str
    role: Role | None  # None은 승인 대기
    verify_code: str | None  # 본인에게만 보여 준다. None은 확인을 마친 계정
    name: str | None  # None이면 승인된 뒤에 화면이 묻는다


def _hash(password: str, salt: str) -> str:
    # OWASP가 권하는 값 가운데 메모리를 16MB만 쓰는 조합
    digest = scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=5)
    return f"{salt}${digest.hex()}"


def _new_hash(password: str) -> str:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise FatalError(f"비밀번호는 {MIN_PASSWORD}~{MAX_PASSWORD}자여야 합니다.")
    return _hash(password, secrets.token_hex(16))


def _new_id() -> str:
    # 승인 기록에 남는 값이라 이메일을 쓰지 않는다
    return "user-" + secrets.token_hex(8)


def _token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def clean_name(name: str) -> str:
    """공백을 정리한 이름. TIL 문서에 들어가므로 제어문자·이메일 형태는 받지 않는다."""
    # 맥에서는 같은 한글이 자음과 모음으로 나뉘어 올 수 있어, 합쳐야 중복을 찾는다
    name = normalize("NFC", " ".join(name.split()))
    if not MIN_NAME <= len(name) <= MAX_NAME or not name.isprintable() or EMAIL_LIKE.search(name):
        raise ValueError("쓸 수 없는 이름입니다.")
    return name


class NameTaken(Exception):
    """다른 사람이 쓰는 이름이다."""


class InvalidEmailCode(Exception):
    """가입 인증 코드가 없거나 만료됐다."""


def _consume(conn: Any, email: str, email_code: str) -> None:
    consumed = conn.execute(
        "delete from signup_codes where email_hash = %s and code_hash = %s and expires_at > now()",
        (digest(email.lower()), digest(email_code)),
    )
    if not consumed.rowcount:
        raise InvalidEmailCode


def signup(email: str, password: str, email_code: str) -> bool:
    """승인을 기다리는 계정을 만든다. 이미 가입한 이메일이면 False."""
    if len(email) > 254 or not re.fullmatch(EMAIL, email):
        raise FatalError("이메일 형식이 아닙니다.")
    with connect() as conn:
        _consume(conn, email, email_code)
        hashed = _new_hash(password)
        added = conn.execute(
            "insert into users (user_id, email, password_hash, verify_code, email_verified)"
            " values (%s, %s, %s, %s, true) on conflict (email) do nothing",
            (_new_id(), email.lower(), hashed, secrets.token_hex(4)),
        )
        return added.rowcount == 1


def login(email: str, password: str, email_code: str = "") -> str | None:
    """맞으면 쿠키에 넣을 토큰을, 틀리면 None을 돌려준다."""
    with connect() as conn:
        row = conn.execute(
            "select user_id, password_hash, email_verified from users"
            " where email = %s and password_hash is not null",
            (email.lower(),),
        ).fetchone()
    # 없는 이메일도 똑같이 계산해, 걸린 시간으로 가입했는지 알 수 없게 한다
    user_id, saved, verified = row or ("", "00" * 16 + "$", False)
    if not secrets.compare_digest(_hash(password, saved.split("$")[0]), saved):
        return None
    if not verified:
        with connect() as conn:
            _consume(conn, email, email_code)
            updated = conn.execute(
                "update users set email_verified = true where user_id = %s and password_hash = %s",
                (user_id, saved),
            )
            if not updated.rowcount:
                return None
    return _open_session(user_id, saved)


def google_login(sub: str, email: str) -> str | None:
    """구글 계정으로 로그인하고, 처음이면 승인을 기다리는 계정을 만든다.

    email은 구글이 확인한 값만 받는다. 새 계정이면 최초 관리자인지도 본다.
    같은 이메일로 비밀번호 가입이 있으면 None. 기존 비밀번호 계정과 자동으로 합치지 않는다.
    """
    with connect() as conn:
        # 구글의 이메일은 바뀔 수 있어 sub로 찾는다
        added = conn.execute(
            "insert into users (user_id, email, google_sub, email_verified)"
            " values (%s, %s, %s, true)"
            " on conflict do nothing",
            (_new_id(), email.lower(), sub),
        )
        row = conn.execute("select user_id from users where google_sub = %s", (sub,)).fetchone()
        if added.rowcount and row and _is_initial_admin(email, sub):
            _grant_first_admin(conn, row[0])
    return _open_session(row[0], None) if row else None


def _is_initial_admin(email: str, sub: str) -> bool:
    """INITIAL_ADMIN_EMAIL과 같은 @gmail.com 계정이고 sub가 정상일 때만 True."""
    # 구글은 다른 도메인 주소의 현재 주인을 email_verified만으로 보증하지 않으므로 gmail만 본다
    # 형식을 먼저 본다. ASCII가 아닌 글자는 소문자로 바꾸면 ASCII가 될 수 있다
    wanted = optional("INITIAL_ADMIN_EMAIL", "")
    both = re.fullmatch(EMAIL, wanted) and re.fullmatch(EMAIL, email)
    sub_ok = isinstance(sub, str) and re.fullmatch(r"[!-~]{1,255}", sub)
    gmail = email.lower().endswith("@gmail.com")
    return bool(both) and wanted.lower() == email.lower() and gmail and bool(sub_ok)


def _grant_first_admin(conn: Any, user_id: str) -> None:
    """관리자가 있은 적이 없을 때만 ADMIN으로 만들고 기록한다."""
    # 역할을 바꾸는 쪽은 모두 role_changes에 적으므로, 이 잠금이 동시에 하는 승인과 순서를 정한다
    conn.execute("lock table role_changes in share row exclusive mode")
    had_admin = conn.execute(
        "select exists (select 1 from users where role = 'ADMIN')"
        " or exists (select 1 from role_changes where 'ADMIN' in (old_role, new_role))"
    ).fetchone()
    if had_admin[0]:
        return
    conn.execute("update users set role = 'ADMIN' where user_id = %s", (user_id,))
    conn.execute(
        "insert into role_changes (user_id, old_role, new_role, changed_by)"
        " values (%s, null, 'ADMIN', 'initial-admin')",
        (user_id,),
    )


def _open_session(user_id: str, password_hash: str | None) -> str | None:
    """확인한 비밀번호가 그사이 바뀌었으면 None."""
    token = secrets.token_urlsafe(32)
    with connect() as conn:
        # 계정을 잠가, 비밀번호를 바꾸면서 로그인을 끊는 일과 겹쳐도 옛 로그인이 남지 않게 한다
        current = conn.execute(
            "select 1 from users where user_id = %s"
            " and password_hash is not distinct from %s for share",
            (user_id, password_hash),
        ).fetchone()
        if current is None:
            return None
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
            "select user_id, email, role, verify_code, name"
            " from login_sessions join users using (user_id)"
            " where token_hash = %s and expires_at > now() and email_verified",
            (_token_hash(token),),
        ).fetchone()
    return User(*row) if row else None


def set_name(user_id: str, name: str) -> bool:
    """승인받은 사람의 이름을 한 번만 정한다. 승인 전이거나 다른 이름이 이미 있으면 False.

    승인 전에 받으면 모르는 사람이 팀원의 이름을 먼저 차지하고, 바꾸게 하면 비운 이름을 다른
    사람이 써서 전에 만든 정제본의 작성자와 구분할 수 없다.
    """
    name = clean_name(name)
    with connect() as conn:
        try:
            changed = conn.execute(
                "update users set name = %s where user_id = %s and role is not null"
                " and (name is null or name = %s)",  # 답을 못 받아 다시 보낸 것은 성공이다
                (name, user_id, name),
            )
        except UniqueViolation:
            raise NameTaken from None
        return changed.rowcount == 1


def fix_invalid_name(user_id: str, name: str, *, admin_id: str | None = None) -> bool:
    """규칙에 맞지 않는 기존 이름만 관리자가 새 이름으로 고친다.

    정상 이름이 이미 있거나 미등록이면 False를 돌려줘 기존 작성자 식별을 보존한다.
    admin_id는 요청한 관리자다. 명령으로 고칠 때만 비운다.
    """
    name = clean_name(name)
    with connect() as conn:
        if admin_id is None:
            rows = conn.execute(
                "select user_id, role, name from users where user_id = %s for update",
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "select user_id, role, name from users"
                " where role = 'ADMIN' or user_id in (%s, %s) order by user_id for update",
                (user_id, admin_id),
            ).fetchall()
        found = {row[0]: row[1:] for row in rows}
        if admin_id is not None and found.get(admin_id, (None,))[0] != "ADMIN":
            raise NotAdmin
        if user_id not in found:
            return False
        _, current_name = found[user_id]
        if current_name is None:
            return False
        try:
            clean_name(current_name)
        except ValueError:
            pass
        else:
            return False
        try:
            conn.execute("update users set name = %s where user_id = %s", (name, user_id))
        except UniqueViolation:
            raise NameTaken from None
        return True


def name_of(user_id: str) -> str | None:
    """계정의 이름(별명)만 조회한다. 없거나 비어 있으면 None이다. 이메일은 읽지 않는다."""
    if not user_id or not user_id.strip():
        return None
    with connect() as conn:
        row = conn.execute("select name from users where user_id = %s", (user_id,)).fetchone()
    return row[0] if row and row[0] is not None else None


def logout(token: str) -> None:
    with connect() as conn:
        conn.execute("delete from login_sessions where token_hash = %s", (_token_hash(token),))


def everyone() -> list[dict[str, Any]]:
    """관리자 화면에 보여 줄 계정. 먼저 가입한 순서."""
    with connect() as conn:
        rows = conn.execute(
            "select user_id, email, role, verify_code is null from users"
            " order by created_at, user_id"
        ).fetchall()
    return [dict(zip(("user_id", "email", "role", "verified"), row, strict=True)) for row in rows]


class NotAdmin(Exception):
    """요청한 사람이 이제 관리자가 아니다."""


class NotVerified(Exception):
    """본인인지 확인하지 않았거나 확인 코드가 틀렸다."""


def set_role(
    user_id: str, role: Role | None, *, admin_id: str | None = None, code: str | None = None
) -> bool:
    """역할을 정해 승인한다. None이면 승인을 취소한다. 없는 계정이면 False.

    admin_id는 요청한 관리자다. 명령으로 바꿀 때만 비운다.
    """
    with connect() as conn:
        # 관리자를 모두 잠가, 두 관리자가 동시에 서로의 권한을 없애면 한쪽만 되게 한다
        rows = conn.execute(
            "select user_id, role, verify_code from users"
            " where role = 'ADMIN' or user_id in (%s, %s) order by user_id for update",
            (user_id, admin_id),
        ).fetchall()
        found = {row[0]: row[1:] for row in rows}
        if admin_id is not None and found.get(admin_id, (None,))[0] != "ADMIN":
            raise NotAdmin
        if user_id not in found:
            return False
        old, expected = found[user_id]
        if role is not None and expected is not None:
            if not secrets.compare_digest((code or "").encode(), expected.encode()):
                raise NotVerified
            expected = None
        conn.execute(
            "update users set role = %s, verify_code = %s where user_id = %s",
            (role, expected, user_id),
        )
        if role != old:
            conn.execute(
                "insert into role_changes (user_id, old_role, new_role, changed_by)"
                " values (%s, %s, %s, %s)",
                (user_id, old, role, admin_id or "command"),
            )
        return True


def set_password(user_id: str, password: str) -> bool:
    """비밀번호를 바꾸고 로그인을 모두 끊는다. 구글로 가입한 계정이면 False."""
    hashed = _new_hash(password)
    with connect() as conn:
        changed = conn.execute(
            "update users set password_hash = %s where user_id = %s and password_hash is not null",
            (hashed, user_id),
        )
        # 계정을 잠근 뒤에 지운다. 순서를 바꾸면 그사이 한 로그인이 남는다
        if changed.rowcount:
            conn.execute("delete from login_sessions where user_id = %s", (user_id,))
        return changed.rowcount == 1


def _main() -> None:
    parser = argparse.ArgumentParser(
        description="가입한 계정의 역할, 비밀번호 또는 부적합한 이름을 바꾼다."
    )
    parser.add_argument("email", help="가입한 이메일")
    # 함께 받으면 하나만 바뀌고 실패할 수 있다
    change = parser.add_mutually_exclusive_group(required=True)
    change.add_argument("--role", choices=["USER", "ADMIN"], help="USER는 팀원, ADMIN은 팀장")
    change.add_argument("--password", action="store_true", help="비밀번호를 새로 입력받는다")
    change.add_argument(
        "--fix-name",
        dest="fix_name",
        help="규칙에 맞지 않는 기존 이름(별명)을 새 이름으로 고친다",
    )
    args = parser.parse_args()
    user = next((user for user in everyone() if user["email"] == args.email.lower()), None)
    if user is None:
        raise SystemExit("가입하지 않은 이메일입니다. 먼저 가입하세요.")
    # 비밀번호와 확인 코드는 명령에 적으면 터미널 기록에 남아서 따로 입력받는다
    try:
        if args.role:
            code = None if user["verified"] else getpass("본인에게 받은 확인 코드: ")
            set_role(user["user_id"], args.role, code=code)
        elif args.fix_name is not None:
            if not fix_invalid_name(user["user_id"], args.fix_name):
                raise SystemExit("고칠 수 없는 이름 상태입니다. 이미 정상 이름이거나 미등록입니다.")
        else:
            password = getpass("새 비밀번호: ")
            if password != getpass("한 번 더: "):
                raise SystemExit("두 비밀번호가 다릅니다.")
            if not set_password(user["user_id"], password):
                raise SystemExit("구글로 가입한 계정이라 비밀번호가 없습니다.")
    except NotVerified:
        raise SystemExit("확인 코드가 틀렸습니다.") from None
    except NameTaken:
        raise SystemExit("다른 사람이 쓰는 이름입니다. 다른 이름을 적어 주세요.") from None
    except (FatalError, ValueError) as error:
        raise SystemExit(str(error)) from None
    print("바꿨습니다.")


if __name__ == "__main__":
    _main()
