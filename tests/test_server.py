"""실제 앱에 로그인, 권한 검사, 오류 응답, 화면이 모두 붙어 있는지 확인한다."""

import pytest
from fastapi.testclient import TestClient

from reelforge.server import app


def test_app_connects_login_and_error_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "")
    client = TestClient(app)
    assert "/app.js" in client.get("/").text
    for url in ("/app.js", "/style.css"):
        assert client.get(url).status_code == 200
    for url in ("/auth/me", "/admin/users"):
        assert client.get(url).status_code == 401
    response = client.get("/auth/google", follow_redirects=False)
    assert (response.status_code, response.json()["code"]) == (500, "FATAL")
