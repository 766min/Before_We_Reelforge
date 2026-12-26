"""로그인과 권한을 실제 DB로 확인한다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adapters import migrate, users
from adapters.db import connect
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError
from reelforge import auth
from reelforge.schedule import schedule_router

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
PASSWORD = "correct-horse-battery"
SCHEDULE = "/admin/schedule"
SIX = {"scan_cron": "0 6 * * *"}


def _client() -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(auth.router)
    app.include_router(schedule_router(lambda: None))
    # Secure 쿠키는 https에서만 돌려보낸다
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def name() -> Iterator[str]:
    migrate.run()
    user_id = "bef71-" + os.urandom(4).hex()
    yield user_id
    with connect() as conn:
        conn.execute("delete from login_sessions where user_id = %s", (user_id,))
        conn.execute("delete from users where user_id = %s", (user_id,))
        conn.execute("delete from app_settings where updated_by = %s", (user_id,))


def _login(client: TestClient, user_id: str, password: str = PASSWORD) -> int:
    body = {"user_id": user_id, "password": password}
    return client.post("/auth/login", json=body).status_code


@needs_db
def test_admin_can_change_the_schedule_and_is_recorded(name: str) -> None:
    users.save(name, PASSWORD, "ADMIN")
    with _client() as client:
        assert _login(client, name) == 204
        assert client.get("/auth/me").json() == {"user_id": name, "role": "ADMIN"}
        assert client.put(SCHEDULE, json=SIX).status_code == 200
    with connect() as conn:
        row = conn.execute("select updated_by from app_settings where key = 'scan_cron'").fetchone()
    assert row == (name,)


@needs_db
def test_role_is_read_again_on_every_request(name: str) -> None:
    users.save(name, PASSWORD, "USER")
    with _client() as client:
        _login(client, name)
        assert client.put(SCHEDULE, json=SIX, headers={"X-Role": "ADMIN"}).status_code == 403
        with connect() as conn:
            conn.execute("update users set role = 'ADMIN' where user_id = %s", (name,))
        assert client.get(SCHEDULE).status_code == 200


@needs_db
def test_wrong_password_and_unknown_id_look_the_same(name: str) -> None:
    users.save(name, PASSWORD, "USER")
    with _client() as client:
        answers = [
            client.post("/auth/login", json={"user_id": user_id, "password": "wrong-password"})
            for user_id in (name, name + "x")
        ]
        assert [answer.status_code for answer in answers] == [401, 401]
        assert answers[0].content == answers[1].content
        assert not client.cookies


@needs_db
def test_session_ends_on_logout_expiry_and_password_change(name: str) -> None:
    users.save(name, PASSWORD, "USER")
    tokens = []
    for end in ("logout", "expire", "password"):
        with _client() as client:
            _login(client, name)
            tokens.append(token := client.cookies[auth.COOKIE])
            if end == "logout":
                assert client.post("/auth/logout").status_code == 204
                assert not client.cookies
            elif end == "expire":
                with connect() as conn:
                    conn.execute(
                        "update login_sessions set expires_at = now() where user_id = %s", (name,)
                    )
            else:
                assert users.save(name, "another-password", "USER") is False
            # 지운 쿠키를 누가 따로 갖고 있다가 보내도 안 된다
            cookie = {"Cookie": f"{auth.COOKIE}={token}"}
            assert client.get("/auth/me", headers=cookie).status_code == 401
    with _client() as client:
        assert _login(client, name) == 401
        assert _login(client, name, "another-password") == 204


@needs_db
def test_password_and_token_are_not_stored(name: str) -> None:
    users.save(name, PASSWORD, "USER")
    token = users.login(name, PASSWORD)
    assert token
    with connect() as conn:
        rows = conn.execute(
            "select u::text || s::text from users u join login_sessions s using (user_id)"
            " where user_id = %s",
            (name,),
        ).fetchall()
    assert len(rows) == 1
    assert PASSWORD not in rows[0][0] and token not in rows[0][0]


@needs_db
def test_cookie_is_hidden_from_scripts_and_other_sites(name: str) -> None:
    users.save(name, PASSWORD, "USER")
    with _client() as client:
        answer = client.post("/auth/login", json={"user_id": name, "password": PASSWORD})
    cookie = answer.headers["set-cookie"].lower()
    assert all(part in cookie for part in ("httponly", "secure", "samesite=lax"))


def test_invalid_login_does_not_echo_the_password() -> None:
    client = TestClient(_client().app)
    answer = client.post("/auth/login", json={"user_id": "Bad ID", "password": PASSWORD})
    assert answer.status_code == 422
    assert PASSWORD not in answer.text


@pytest.mark.parametrize(
    ("user_id", "password"), [("Bad ID", PASSWORD), ("minji\n", PASSWORD), ("minji", "short")]
)
def test_rejects_bad_accounts_before_saving(user_id: str, password: str) -> None:
    with pytest.raises(FatalError):
        users.save(user_id, password, "USER")
