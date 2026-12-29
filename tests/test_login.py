"""가입, 로그인과 권한을 실제 DB로 확인한다. 시험용 DB는 CI에만 있고 구글은 가짜로 대신한다."""

import os
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from typing import Any
from unicodedata import normalize
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from adapters import google_login, migrate, signup_mail, users
from adapters.db import connect
from adapters.google_login import GoogleUser
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, RetryableError
from reelforge import auth
from reelforge.schedule import schedule_router

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
PASSWORD = "correct-horse-battery"
SCHEDULE = "/admin/schedule"
SIX = {"scan_cron": "0 6 * * *"}


@pytest.fixture(autouse=True)
def google_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "client-fake")
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_SECRET", "secret-fake")
    monkeypatch.setenv("GOOGLE_LOGIN_REDIRECT_URI", "https://testserver/auth/google/callback")


def _client() -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(auth.router)
    app.include_router(schedule_router(lambda: None))
    # Secure 쿠키는 https에서만 돌려보낸다
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


@pytest.fixture
def email() -> Iterator[str]:
    """시험마다 다른 이메일. 앞에 글자를 붙인 이메일도 함께 지운다."""
    migrate.run()
    domain = os.urandom(4).hex() + ".test"
    yield "me@" + domain
    with connect() as conn:
        mine = "(select user_id from users where email like %s)"
        for table, column in (("login_sessions", "user_id"), ("app_settings", "updated_by")):
            conn.execute(f"delete from {table} where {column} in {mine}".encode(), ("%@" + domain,))
        conn.execute(f"delete from role_changes where user_id in {mine}".encode(), ("%@" + domain,))
        conn.execute("delete from users where email like %s", ("%@" + domain,))


def _login(client: TestClient, email: str, password: str = PASSWORD) -> int:
    body = {"email": email, "password": password}
    return client.post("/auth/login", json=body).status_code


def _join(email: str, role: users.Role | None = None) -> str:
    """가입하고 역할을 정한 계정의 ID."""
    with patch.object(signup_mail, "deliver") as mail:
        signup_mail.issue(email)
        assert users.signup(email, PASSWORD, mail.call_args.args[1])
    user_id: str = next(u["user_id"] for u in users.everyone() if u["email"] == email)
    if role:
        with connect() as conn:
            code = conn.execute(
                "select verify_code from users where user_id = %s", (user_id,)
            ).fetchone()
        assert code and users.set_role(user_id, role, code=code[0])
    return user_id


@needs_db
def test_new_account_waits_until_an_admin_approves(email: str) -> None:
    admin_id = _join("boss-" + email, "ADMIN")
    with _client() as admin, _client() as member:
        body = {"email": email.upper(), "password": PASSWORD}
        with patch.object(signup_mail, "deliver") as mail:
            assert member.post("/auth/email-code", json={"email": email}).status_code == 200
            body["email_code"] = mail.call_args.args[1]
            wrong = body | {"email": "other-" + email}
            assert member.post("/auth/signup", json=wrong).status_code == 400
            assert member.post("/auth/signup", json=body).status_code == 204
            assert member.post("/auth/signup", json=body).status_code == 400
            signup_mail.issue(email)
            body["email_code"] = mail.call_args.args[1]
        assert member.post("/auth/signup", json=body | {"email": email}).status_code == 409
        assert _login(member, email) == 204
        me = member.get("/auth/me").json()
        assert (me["email"], me["role"], me.pop("name")) == (email, None, None)
        assert email not in me["user_id"]
        # 헤더로 역할을 속여도 쓰지 않는다
        assert member.get(SCHEDULE, headers={"X-Role": "ADMIN"}).status_code == 403

        mine = f"/admin/users/{me['user_id']}"
        assert member.put(mine, json={"role": "ADMIN"}).status_code == 403
        assert _login(admin, "boss-" + email) == 204
        # 관리자 승인용 코드는 가입 메일 코드와 별개이고 목록에 없다
        code = me.pop("verify_code")
        assert code and me | {"verified": False} in admin.get("/admin/users").json()
        for wrong in ({}, {"code": "wrong"}):
            assert admin.put(mine, json={"role": "ADMIN"} | wrong).status_code == 409
        assert member.get("/auth/me").json()["role"] is None
        assert admin.put(mine, json={"role": "USER", "code": code}).status_code == 204
        assert member.get(SCHEDULE).status_code == 403
        for role, allowed in (("ADMIN", 200), (None, 403)):
            assert admin.put(mine, json={"role": role}).status_code == 204
            assert member.get(SCHEDULE).status_code == allowed
        with connect() as conn:
            changes = conn.execute(
                "select old_role, new_role, changed_by from role_changes"
                " where user_id = %s order by change_id",
                (me["user_id"],),
            ).fetchall()
        assert changes == [
            (None, "USER", admin_id),
            ("USER", "ADMIN", admin_id),
            ("ADMIN", None, admin_id),
        ]
        assert admin.put(f"/admin/users/{admin_id}", json={"role": None}).status_code == 409
        assert admin.put("/admin/users/none", json={"role": "USER"}).status_code == 404
        missing = admin.put(f"{mine}%00", json={"role": "USER"})
        assert missing.status_code == 404
        assert me["user_id"] not in missing.text


@needs_db
def test_schedule_change_records_the_admin(email: str) -> None:
    admin_id = _join(email, "ADMIN")
    with _client() as client:
        _login(client, email)
        assert client.put(SCHEDULE, json=SIX).status_code == 200
    with connect() as conn:
        row = conn.execute("select updated_by from app_settings where key = 'scan_cron'").fetchone()
    assert row == (admin_id,)


@needs_db
def test_wrong_password_unknown_email_and_google_account_look_the_same(email: str) -> None:
    _join(email)
    users.google_login("sub-" + email, "google-" + email)
    with _client() as client:
        answers = [
            client.post("/auth/login", json={"email": name + email, "password": "wrong-password"})
            for name in ("", "nobody-", "google-")
        ]
        assert [answer.status_code for answer in answers] == [401] * 3
        assert len({answer.content for answer in answers}) == 1
        assert not client.cookies


@needs_db
def test_session_ends_on_logout_expiry_and_password_change(email: str) -> None:
    user_id = _join(email)
    for end in ("logout", "expire", "password"):
        with _client() as client:
            _login(client, email)
            token = client.cookies[auth.COOKIE]
            if end == "logout":
                assert client.post("/auth/logout").status_code == 204
                assert not client.cookies
            elif end == "expire":
                with connect() as conn:
                    conn.execute(
                        "update login_sessions set expires_at = now() where user_id = %s",
                        (user_id,),
                    )
            else:
                assert users.set_password(user_id, "another-password")
            # 지운 쿠키를 누가 따로 갖고 있다가 보내도 안 된다
            cookie = {"Cookie": f"{auth.COOKIE}={token}"}
            assert client.get("/auth/me", headers=cookie).status_code == 401
    with _client() as client:
        assert _login(client, email) == 401
        assert _login(client, email, "another-password") == 204


def _wait_for_locks(count: int) -> None:
    """다른 연결 count개가 잠금을 기다릴 때까지 기다린다."""
    waiting = 0
    limit = monotonic() + 10
    while waiting < count and monotonic() < limit:
        sleep(0.02)
        with connect() as conn:
            row = conn.execute(
                # pg_locks는 같은 서버의 다른 DB까지 센다
                "select count(*) from pg_stat_activity"
                " where datname = current_database() and wait_event_type = 'Lock'"
            ).fetchone()
        waiting = row[0] if row else 0
    assert waiting == count


@needs_db
def test_login_during_a_password_change_is_refused(email: str) -> None:
    user_id = _join(email)
    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            conn.execute(
                "update users set password_hash = 'new$hash' where user_id = %s", (user_id,)
            )
            old = pool.submit(users.login, email, PASSWORD)
            _wait_for_locks(1)
        assert old.result(timeout=10) is None


@needs_db
def test_password_change_ends_a_login_in_progress(email: str) -> None:
    user_id = _join(email)
    with ThreadPoolExecutor(2) as pool:
        with connect() as conn:
            # 로그인이 비밀번호를 확인하고 저장하기 직전에 멈추게 한다
            conn.execute("lock table login_sessions in share mode")
            old = pool.submit(users.login, email, PASSWORD)
            _wait_for_locks(1)
            change = pool.submit(users.set_password, user_id, "another-password")
            _wait_for_locks(2)
        token = old.result(timeout=10)
        assert change.result(timeout=10)
    assert token and users.find(token) is None


@needs_db
def test_admins_cannot_remove_each_other_at_once(email: str) -> None:
    first, second = _join(email, "ADMIN"), _join("b-" + email, "ADMIN")
    with ThreadPoolExecutor(2) as pool:
        with connect() as conn:
            conn.execute("select 1 from users where user_id = %s for update", (min(first, second),))
            jobs = [
                pool.submit(users.set_role, target, None, admin_id=admin)
                for target, admin in ((first, second), (second, first))
            ]
            _wait_for_locks(2)
        errors = [type(job.exception(timeout=10)) for job in jobs]
    # 먼저 한 쪽만 되고, 권한을 잃은 쪽의 요청은 거절된다
    assert sorted(error.__name__ for error in errors) == ["NoneType", "NotAdmin"]
    left = [u["role"] for u in users.everyone() if u["user_id"] in (first, second)]
    assert sorted(left, key=str) == ["ADMIN", None]


@needs_db
def test_password_reset_leaves_a_google_login_alone(email: str) -> None:
    token = users.google_login("sub-" + email, email)
    assert token and (user := users.find(token))
    assert users.set_password(user.user_id, "another-password") is False
    assert users.find(token) == user


@needs_db
def test_password_and_token_are_not_stored(email: str) -> None:
    _join(email)
    token = users.login(email, PASSWORD)
    assert token
    with connect() as conn:
        rows = conn.execute(
            "select u::text || s::text from users u join login_sessions s using (user_id)"
            " where email = %s",
            (email,),
        ).fetchall()
    assert len(rows) == 1
    assert PASSWORD not in rows[0][0] and token not in rows[0][0]


def _google(client: TestClient, monkeypatch: pytest.MonkeyPatch, user: GoogleUser) -> Any:
    """구글 화면에서 동의하고 돌아온 것처럼 한다."""
    monkeypatch.setattr(google_login, "identify", lambda code: user)
    query = parse_qs(urlsplit(client.get("/auth/google").headers["location"]).query)
    return client.get("/auth/google/callback", params={"code": "c", "state": query["state"][0]})


@needs_db
def test_google_account_is_found_by_sub(email: str, monkeypatch: pytest.MonkeyPatch) -> None:
    found = []
    # 구글에서 이메일을 바꿔도 같은 계정이다
    for name in (email, "new-" + email):
        with _client() as client:
            answer = _google(client, monkeypatch, GoogleUser("sub-" + email, name))
            assert (answer.status_code, answer.headers["location"]) == (303, "/")
            cookie = answer.headers["set-cookie"].lower()
            assert all(part in cookie for part in ("httponly", "secure", "samesite=lax"))
            found.append(client.get("/auth/me").json())
    assert found[0] == found[1]
    assert found[0]["role"] is None


@needs_db
def test_name_is_set_once_after_approval(email: str) -> None:
    def save(client: TestClient, name: str) -> int:
        return client.put("/auth/me/name", json={"name": name}).status_code

    member_id, other_id = _join(email, "USER"), _join("other-" + email)
    with _client() as member, _client() as other:
        assert save(member, "돌돌이 kim") == 401
        _login(member, email)
        _login(other, "other-" + email)
        # 승인 전에는 이름을 차지할 수 없다
        assert save(other, "돌돌이 kim") == 403
        assert users.set_name(other_id, "돌돌이 kim") is False
        for wrong in ("", " 가 \n", "가" * 21, "돌돌\u200b이", "돌\0이"):
            assert save(member, wrong) == 422
        assert save(member, "  돌돌이   kim ") == 204
        # 답을 못 받아 같은 이름을 다시 보낸 것은 괜찮고, 다른 이름으로는 못 바꾼다
        assert [save(member, name) for name in ("돌돌이 kim", "새 이름")] == [204, 409]
        assert member.get("/auth/me").json()["name"] == "돌돌이 kim"

        with connect() as conn:
            conn.execute(
                "update users set role = 'USER', verify_code = null where user_id = %s", (other_id,)
            )
        users.set_role(member_id, None)  # 승인을 취소해도 전에 쓴 이름은 남는다
        # 대소문자만 다르거나 한글을 나눠 적어도 같은 이름이다
        assert save(other, normalize("NFD", "돌돌이 KIM")) == 409
        assert other.get("/auth/me").json()["name"] is None


@needs_db
def test_two_people_cannot_take_a_name_at_once(email: str) -> None:
    first, second = _join(email, "USER"), _join("b-" + email, "USER")
    name = os.urandom(4).hex()
    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            conn.execute("update users set name = %s where user_id = %s", (name, first))
            late = pool.submit(users.set_name, second, name)
            _wait_for_locks(1)
        assert isinstance(late.exception(timeout=10), users.NameTaken)


@needs_db
def test_email_like_name_is_rejected_and_preserves_existing(email: str) -> None:
    member_id = _join(email, "USER")
    bad_names = ("a@b.co", "user@example.com", "팀원 a@b.co")
    with _client() as member:
        _login(member, email)
        for bad in bad_names:
            assert member.put("/auth/me/name", json={"name": bad}).status_code == 422
            with pytest.raises(ValueError, match="쓸 수 없는 이름"):
                users.set_name(member_id, bad)
            assert member.get("/auth/me").json()["name"] is None
            assert users.name_of(member_id) is None

        assert member.put("/auth/me/name", json={"name": "정상 별명"}).status_code == 204
        for bad in bad_names:
            assert member.put("/auth/me/name", json={"name": bad}).status_code == 422
            with pytest.raises(ValueError, match="쓸 수 없는 이름"):
                users.set_name(member_id, bad)
            assert member.get("/auth/me").json()["name"] == "정상 별명"


@needs_db
def test_fix_invalid_name_rules_and_cli(
    email: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    admin_id = _join("boss-" + email, "ADMIN")
    member_id = _join(email, "USER")
    other_id = _join("other-" + email, "USER")
    cli_email = "cli-" + email
    cli_id = _join(cli_email, "USER")
    taken = f"사용중{os.urandom(2).hex()}"
    fixed = f"정정됨{os.urandom(2).hex()}"
    cli_fixed = f"명령수정{os.urandom(2).hex()}"
    legacy = f"{os.urandom(3).hex()}@a.co"
    cli_legacy = f"{os.urandom(3).hex()}@a.co"

    assert users.set_name(other_id, taken) is True
    assert users.fix_invalid_name(member_id, fixed, admin_id=admin_id) is False
    assert users.name_of(member_id) is None

    with connect() as conn:
        conn.execute("update users set name = %s where user_id = %s", (legacy, member_id))
        conn.execute("update users set name = %s where user_id = %s", (cli_legacy, cli_id))

    with pytest.raises(users.NotAdmin):
        users.fix_invalid_name(member_id, fixed, admin_id=other_id)
    with pytest.raises(users.NotAdmin):
        users.fix_invalid_name(member_id, fixed, admin_id="missing-admin")
    with pytest.raises(ValueError, match="쓸 수 없는 이름"):
        users.fix_invalid_name(member_id, "a@b.co", admin_id=admin_id)
    with pytest.raises(users.NameTaken):
        users.fix_invalid_name(member_id, taken, admin_id=admin_id)
    assert users.name_of(member_id) == legacy

    assert users.fix_invalid_name("missing-user", fixed, admin_id=admin_id) is False
    assert users.fix_invalid_name(member_id, fixed, admin_id=admin_id) is True
    assert users.name_of(member_id) == fixed
    assert users.fix_invalid_name(member_id, "다른 이름", admin_id=admin_id) is False
    assert users.name_of(member_id) == fixed

    def run(*args: str) -> None:
        monkeypatch.setattr(sys, "argv", ["users", *args])
        users._main()

    with pytest.raises(SystemExit, match="다른 사람이 쓰는 이름"):
        run(cli_email, "--fix-name", taken)
    with pytest.raises(SystemExit, match="쓸 수 없는 이름"):
        run(cli_email, "--fix-name", "")
    assert users.name_of(cli_id) == cli_legacy

    run(cli_email, "--fix-name", cli_fixed)
    assert users.name_of(cli_id) == cli_fixed
    with pytest.raises(SystemExit, match="고칠 수 없는 이름 상태"):
        run(cli_email, "--fix-name", "다른 이름")
    assert users.name_of(cli_id) == cli_fixed
    output = capsys.readouterr()
    assert legacy not in output.out + output.err
    assert cli_legacy not in output.out + output.err


@needs_db
def test_google_does_not_open_a_password_account(
    email: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _join(email, "ADMIN")
    with _client() as client:
        answer = _google(client, monkeypatch, GoogleUser("sub-" + email, email))
        assert answer.headers["location"] == "/?error=password"
        assert auth.COOKIE not in client.cookies


@pytest.fixture
def empty_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """관리자가 있은 적 없는 DB. 함께 쓰는 DB에는 다른 시험의 관리자가 있을 수 있다."""
    url = os.environ["DATABASE_URL"]
    name = "bef285_" + os.urandom(4).hex()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create database {name}".encode())
        try:
            monkeypatch.setenv("DATABASE_URL", make_conninfo(url, dbname=name))
            migrate.run()
            yield
        finally:
            conn.execute(f"drop database {name} with (force)".encode())


BOSS = "fake-boss@gmail.com"


def _roles() -> tuple[list[str | None], list[tuple[Any, ...]]]:
    with connect() as conn:
        changes = conn.execute(
            "select old_role, new_role, changed_by from role_changes order by change_id"
        ).fetchall()
    return [user["role"] for user in users.everyone()], changes


@needs_db
def test_initial_admin_signs_in_once_and_is_never_promoted_again(
    empty_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", "Fake-Boss@Gmail.com")
    monkeypatch.setattr(signup_mail, "allowed", lambda *args: True)
    with _client() as other, _client() as boss:
        _google(other, monkeypatch, GoogleUser("sub-other", "other@example.test"))
        assert other.get("/auth/me").json()["role"] is None
        _google(boss, monkeypatch, GoogleUser("sub-boss", BOSS))
        me = boss.get("/auth/me").json()
        assert me["role"] == "ADMIN"
        assert _roles()[1] == [(None, "ADMIN", "initial-admin")]
        assert users.set_role(me["user_id"], None)
        _google(boss, monkeypatch, GoogleUser("sub-boss", BOSS))
        assert boss.get("/auth/me").json()["role"] is None
        # 회수한 기록만 남아도, 새 계정의 첫 로그인이어도 주지 않는다
        monkeypatch.setenv("INITIAL_ADMIN_EMAIL", "next@gmail.com")
        _google(boss, monkeypatch, GoogleUser("sub-next", "next@gmail.com"))
        assert boss.get("/auth/me").json()["role"] is None
    assert len(_roles()[1]) == 2


@needs_db
@pytest.mark.parametrize("setting", ["", f"{BOSS},else@example.test"])
def test_unset_wrong_or_broken_setting_grants_nothing(
    empty_db: None, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", setting)
    assert users.google_login("sub-boss", BOSS)
    # 설정을 고쳐도 이미 가입한 계정은 올리지 않는다
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", BOSS)
    assert users.google_login("sub-boss", BOSS)
    assert _roles() == ([None], [])


@needs_db
@pytest.mark.parametrize(
    ("login", "sub"),
    [
        ("boss@example.test", "sub-boss"),  # 외부 도메인
        ("boss@gmail.com.example.test", "sub-boss"),  # gmail.com을 앞에 붙인 도메인
        (BOSS, ""),
        (BOSS, "sub boss"),
        (BOSS, "sub-한글"),
    ],
)
def test_initial_admin_needs_a_gmail_address_and_a_valid_sub(
    empty_db: None, monkeypatch: pytest.MonkeyPatch, login: str, sub: str
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", login)
    assert users.google_login(sub, login)
    assert _roles() == ([None], [])


@needs_db
def test_password_signup_and_existing_admin_get_no_initial_admin(
    empty_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", BOSS)
    _join(BOSS)
    assert users.google_login("sub-boss", BOSS) is None
    assert _roles() == ([None], [])
    # 기록 없이 DB에 직접 만든 관리자도 있는 것으로 본다
    with connect() as conn:
        conn.execute("update users set role = 'ADMIN', verify_code = null")
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", "late@gmail.com")
    assert users.google_login("sub-late", "late@gmail.com")
    assert _roles() == (["ADMIN", None], [])


@needs_db
def test_initial_admin_logins_at_once_grant_once(
    empty_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", BOSS)
    with ThreadPoolExecutor(4) as pool:
        tokens = list(pool.map(lambda _: users.google_login("sub-boss", BOSS), range(4)))
    assert all(tokens)
    assert _roles() == (["ADMIN"], [(None, "ADMIN", "initial-admin")])


@needs_db
def test_initial_admin_waits_for_an_approval_in_progress(
    empty_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_EMAIL", BOSS)
    other = _join("other@example.test")
    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            # 다른 계정에 ADMIN을 주고 아직 저장하지 않은 상태
            conn.execute(
                "update users set role = 'ADMIN', verify_code = null where user_id = %s", (other,)
            )
            conn.execute(
                "insert into role_changes (user_id, new_role, changed_by)"
                " values (%s, 'ADMIN', 'command')",
                (other,),
            )
            late = pool.submit(users.google_login, "sub-boss", BOSS)
            _wait_for_locks(1)
        assert late.result(timeout=10)
    assert _roles()[0] == ["ADMIN", None]


def test_google_callback_needs_the_browser_that_started(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(code: str) -> None:
        raise AssertionError("확인하기 전에 구글에 보냈다")

    monkeypatch.setattr(google_login, "identify", never)
    client = TestClient(_client().app, base_url="https://testserver", follow_redirects=False)

    def back(**params: str) -> str:
        return client.get("/auth/google/callback", params=params).headers["location"]

    assert back(code="c") == "/?error=retry"
    assert back(code="c", state="다른 값") == "/?error=retry"
    client.get("/auth/google")
    assert back(code="c", state="다른 값") == "/?error=retry"
    state = client.cookies[auth.STATE_COOKIE]
    assert back(error="access_denied", state=state) == "/?error=google"


def test_google_trouble_returns_to_the_login_screen(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(signup_mail, "allowed", lambda *args: True)
    private = "비공개 문구"

    def broken(*_: str) -> None:
        raise RetryableError(private)

    client = _client()
    # 구글에 연결하지 못했을 때, 그다음에는 DB에 저장하지 못했을 때
    for target, name in ((google_login, "identify"), (users, "google_login")):
        with monkeypatch.context() as patch:
            patch.setattr(google_login, "identify", lambda code: GoogleUser("1", "a@b.test"))
            patch.setattr(target, name, broken)
            client.get("/auth/google")
            state = client.cookies[auth.STATE_COOKIE]
            answer = client.get("/auth/google/callback", params={"code": "c", "state": state})
        assert (answer.status_code, answer.headers["location"]) == (303, "/?error=unavailable")
        assert auth.COOKIE not in client.cookies
    assert "RetryableError" in caplog.text
    assert private not in caplog.text


def _answer(token: httpx.Response, user: httpx.Response) -> Callable[[], httpx.Client]:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == google_login.TOKEN_URL:
            assert parse_qs(request.content.decode())["client_secret"] == ["secret-fake"]
            return token
        assert str(request.url) == google_login.USER_URL
        assert request.headers["authorization"] == "Bearer t"
        return user

    return lambda: httpx.Client(transport=httpx.MockTransport(handle))


def test_google_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    good = httpx.Response(200, json={"access_token": "t"})
    user = {"sub": "1", "email": "a@b.test", "email_verified": True}

    def identify(token: httpx.Response, body: dict[str, object] = user) -> GoogleUser | None:
        monkeypatch.setattr(google_login, "_client", _answer(token, httpx.Response(200, json=body)))
        return google_login.identify("code")

    assert identify(good) == GoogleUser("1", "a@b.test")
    assert identify(good, user | {"email_verified": False}) is None
    assert identify(httpx.Response(400, json={"error": "invalid_grant"})) is None
    with pytest.raises(FatalError, match="GOOGLE_LOGIN"):
        identify(httpx.Response(401, json={"error": "invalid_client"}))
    with pytest.raises(RetryableError):
        identify(httpx.Response(503))


def test_invalid_request_does_not_echo_the_password() -> None:
    client = TestClient(_client().app)
    for body in ({"email": "bad", "password": PASSWORD}, {"email": "a@b.test", "password": "짧다"}):
        answer = client.post("/auth/signup", json=body)
        assert answer.status_code == 422
        assert body["password"] not in answer.text


@needs_db
def test_command_makes_the_first_admin(
    email: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(*args: str, typed: tuple[str, ...] = ()) -> None:
        answers = iter(typed)
        monkeypatch.setattr(users, "getpass", lambda prompt: next(answers))
        monkeypatch.setattr(sys, "argv", ["users", *args])
        users._main()

    with pytest.raises(SystemExit, match="먼저 가입"):
        run(email, "--role", "ADMIN")
    _join(email)
    token = users.login(email, PASSWORD)
    assert token and (user := users.find(token)) and user.verify_code
    with pytest.raises(SystemExit, match="코드가 틀렸습니다"):
        run(email, "--role", "ADMIN", typed=("wrong",))
    # 하나만 바뀌고 실패하지 않게 함께 쓰는 것은 거절한다
    with pytest.raises(SystemExit):
        run(email, "--role", "ADMIN", "--password", typed=("another-password",) * 2)
    assert users.find(token) == user
    run(email, "--role", "ADMIN", typed=(user.verify_code,))
    assert (found := users.find(token)) and found.role == "ADMIN"
    run(email, "--password", typed=("another-password",) * 2)
    assert users.find(token) is None
    assert users.login(email, "another-password")
    output = capsys.readouterr()
    assert not any(
        value in output.out + output.err for value in ("another-password", user.verify_code)
    )


def test_hidden_docs() -> None:
    from reelforge.server import ORIGIN, app

    with TestClient(app, base_url=ORIGIN) as client:
        for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            assert client.get(path).status_code == 404


def test_throttle_before_password_work() -> None:
    body = {"email": "test@example.org", "password": PASSWORD}
    client = _client()
    with (
        patch.object(signup_mail, "allowed", return_value=False),
        patch.object(users, "_hash") as costly,
    ):
        assert client.post("/auth/login", json=body).status_code == 429
        body["email_code"] = "a" * 32
        assert client.post("/auth/signup", json=body).status_code == 429
        costly.assert_not_called()


@needs_db
def test_limit_and_expiration(email: str) -> None:
    for _ in range(3):
        assert signup_mail.allowed("mail", email, email)
    assert not signup_mail.allowed("mail", "other", email.upper())
    with patch.object(signup_mail, "deliver") as mail:
        signup_mail.issue(email)
    with connect() as conn:
        conn.execute(
            "update signup_codes set expires_at=now() where email_hash=%s",
            (signup_mail.digest(email),),
        )
    with pytest.raises(users.InvalidEmailCode):
        users.signup(email, PASSWORD, mail.call_args.args[1])


@needs_db
def test_parallel_and_other_email_attempts_cannot_pass_the_limit(email: str) -> None:
    def attempts(count: int, address: Callable[[int], str]) -> int:
        with ThreadPoolExecutor(8) as pool:
            return sum(
                pool.map(lambda n: signup_mail.allowed("login", email, address(n)), range(count))
            )

    # 이 시험이 쓰는 두 칸만 되돌린다. 다른 시험이나 행은 건드리지 않는다
    own = [
        signup_mail.digest(f"login:ip:{email}"),
        signup_mail.digest(f"login:email:{email.lower()}"),
    ]
    # 동시에 보내도 이메일별 10회. 시간이 지나면 다시 10회까지만 받는다
    for _ in range(2):
        assert attempts(16, lambda _: email) == 10
        with connect() as conn:
            conn.execute("update auth_limits set expires_at = now() where bucket = any(%s)", (own,))
    # 이메일을 바꿔 가며 보내도 IP별 30회
    assert attempts(36, lambda n: f"{n}-{email}") == 30


@needs_db
def test_limit_refuses_the_right_password_too(email: str) -> None:
    _join(email)
    for _ in range(10):  # 다른 테스트와 함께 쓰는 IP의 한도를 쓰지 않게 주소를 따로 둔다
        assert signup_mail.allowed("login", email, email)
    with _client() as client:
        assert _login(client, email) == 429
        assert not client.cookies


@needs_db
def test_one_code_works_once_even_in_parallel(email: str) -> None:
    with patch.object(signup_mail, "deliver") as mail:
        signup_mail.issue(email)

    def join(_: int) -> str:
        try:
            return "joined" if users.signup(email, PASSWORD, mail.call_args.args[1]) else "taken"
        except users.InvalidEmailCode:
            return "used"

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(join, range(4))) == ["joined", "used", "used", "used"]


def test_google_over_the_limit_returns_to_the_login_screen() -> None:
    client = _client()
    with (
        patch.object(signup_mail, "allowed", return_value=False),
        patch.object(google_login, "identify") as identify,
        patch.object(users, "google_login") as save,
    ):
        client.get("/auth/google")
        params = {"code": "c", "state": client.cookies[auth.STATE_COOKIE]}
        answer = client.get("/auth/google/callback", params=params)
    assert (answer.status_code, answer.headers["location"]) == (303, "/?error=unavailable")
    identify.assert_not_called()
    save.assert_not_called()
    assert auth.COOKIE not in client.cookies


def test_signup_mail_uses_tls_and_one_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "SMTP_HOST": "smtp.example.org",
        "SMTP_USER": "test",
        "SMTP_PASSWORD": "dummy",
        "SMTP_PORT": "465",
        "SMTP_FROM": "sender@example.org",
    }.items():
        monkeypatch.setenv(key, value)
    with patch("adapters.signup_mail.smtplib.SMTP_SSL") as smtp:
        signup_mail.deliver("member@example.org", "a" * 32)
        assert smtp.call_args.kwargs["context"].check_hostname
        server = smtp.return_value.__enter__.return_value
        server.login.assert_called_once()
        sent = server.send_message.call_args
        assert sent.kwargs["to_addrs"] == ["member@example.org"]
        assert "a" * 32 in sent.args[0].get_content()
        assert "a" * 32 not in sent.args[0]["Subject"]
        number = signup_mail.mail_number("a" * 32)
        assert number in sent.args[0]["Subject"] and number in sent.args[0].get_content()
        server.send_message.side_effect = OSError("private provider error")
        with pytest.raises(RetryableError) as caught:
            signup_mail.deliver("member@example.org", "b" * 32)
        assert "private provider error" not in str(caught.value)


def test_no_mail_without_single_valid_address() -> None:
    client = _client()
    for email in ("a@example.org,b@example.org", "a@example.org\nBcc: b@example.org"):
        assert client.post("/auth/email-code", json={"email": email}).status_code == 422


@needs_db
def test_old_account_needs_mail_even_with_admin_role(email: str) -> None:
    user_id = _join(email, "ADMIN")
    token = users.login(email, PASSWORD)
    assert token
    with connect() as conn:
        conn.execute("update users set email_verified=false where user_id=%s", (user_id,))
    assert users.find(token) is None
    with _client() as client, patch.object(signup_mail, "deliver") as mail:
        assert _login(client, email) == 403
        assert client.get("/admin/users").status_code == 401
        assert client.post("/auth/email-code", json={"email": email}).status_code == 200
        body = {"email": email, "password": PASSWORD, "email_code": mail.call_args.args[1]}
        assert client.post("/auth/login", json=body).status_code == 204
        assert client.get("/admin/users").status_code == 200


def test_mail_not_sent_when_commit_fails() -> None:
    with patch.object(signup_mail, "connect") as db, patch.object(signup_mail, "deliver") as send:
        db.return_value.__exit__.side_effect = RetryableError("commit failed")
        with pytest.raises(RetryableError):
            signup_mail.issue("member@example.org")
        send.assert_not_called()


@needs_db
def test_mail_ack_lost_and_resend(email: str) -> None:
    def status() -> str:
        with connect() as conn:
            row = conn.execute(
                "select delivery from signup_codes where email_hash=%s",
                (signup_mail.digest(email),),
            ).fetchone()
            assert row
            return str(row[0])

    def lose_ack(recipient: str, code: str) -> None:
        assert status() == "pending"
        raise RetryableError("no reply")

    with patch.object(signup_mail, "deliver", side_effect=lose_ack) as send:
        with pytest.raises(RetryableError):
            signup_mail.issue(email)
        first = send.call_args.args[1]
    assert status() == "unknown"
    with patch.object(signup_mail, "deliver") as resend:
        signup_mail.issue(email)
    assert status() == "accepted"
    with pytest.raises(users.InvalidEmailCode):
        users.signup(email, PASSWORD, first)
    assert users.signup(email, PASSWORD, resend.call_args.args[1])


@needs_db
def test_delivered_code_survives_uncertain_status(email: str) -> None:
    with patch.object(signup_mail, "deliver", side_effect=RetryableError("lost")) as mail:
        with pytest.raises(RetryableError):
            signup_mail.issue(email)
    assert users.signup(email, PASSWORD, mail.call_args.args[1])


@needs_db
def test_overlapping_mail_requests_can_be_told_apart(email: str) -> None:
    """먼저 요청한 메일이 나중에 도착해도 어느 코드가 최신인지 알 수 있어야 한다."""
    client = _client()
    codes: list[str] = []
    answers: list[Any] = []

    def ask() -> None:
        answers.append(client.post("/auth/email-code", json={"email": email}))

    def deliver(_: str, code: str) -> None:
        codes.append(code)
        if len(codes) == 1:  # 첫 메일을 보내는 동안 두 번째 요청이 먼저 끝난다
            with ThreadPoolExecutor(1) as pool:
                pool.submit(ask).result()

    with patch.object(signup_mail, "deliver", side_effect=deliver):
        ask()
    old, new = codes
    newest, first = answers
    assert newest.json() == {"mail_number": signup_mail.mail_number(new)}
    assert first.status_code == 409 and "메일 번호" in first.json()["detail"]
    with pytest.raises(users.InvalidEmailCode):
        users.signup(email, PASSWORD, old)
    assert users.signup(email, PASSWORD, new)
