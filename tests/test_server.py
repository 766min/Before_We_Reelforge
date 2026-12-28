"""실제 앱에 로그인, 권한 검사, 오류 응답, 화면이 모두 붙어 있는지 확인한다."""

import os
import re

import pytest
from fastapi.testclient import TestClient

from reelforge.server import ORIGIN, app


def test_app_connects_login_and_error_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "")
    client = TestClient(app, base_url=ORIGIN)
    for url in ("/auth/me", "/admin/users"):
        assert client.get(url).status_code == 401
    assert client.post("/auth/login", json={}).json()["code"] == "INVALID_REQUEST"
    response = client.get("/auth/google", follow_redirects=False)
    assert response.headers["location"] == "/?error=unavailable"


@pytest.mark.skipif("CI" not in os.environ, reason="화면을 만들어야 한다 (npm run build)")
def test_app_serves_the_built_screen() -> None:
    client = TestClient(app, base_url=ORIGIN)
    page = client.get("/")
    assert page.status_code == 200
    files = set(re.findall(r'"(/_next/[^"]+\.(?:js|css))"', page.text))
    assert files and all(client.get(file).status_code == 200 for file in files)


def test_host_origin_headers_and_google(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("reelforge.server.ORIGIN", "https://app.example.org")
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "test")
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_SECRET", "test")
    monkeypatch.setenv("GOOGLE_LOGIN_REDIRECT_URI", "https://app.example.org/auth/google/callback")
    client = TestClient(app, base_url="https://app.example.org", follow_redirects=False)
    assert client.get("/", headers={"host": "app.example.org.evil.test"}).status_code == 400
    for origin in ("https://wrong.test", "null", "http://app.example.org"):
        assert client.post("/auth/logout", headers={"origin": origin}).status_code == 403
    assert (
        client.post("/auth/logout", headers={"origin": "https://app.example.org"}).status_code
        == 204
    )
    answer = client.get("/auth/google")
    assert answer.status_code == 303 and answer.headers["location"].startswith("https://")
    assert answer.headers["cache-control"] == "no-store"
    assert answer.headers["x-frame-options"] == "DENY"
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert "max-age" in answer.headers["strict-transport-security"]
    assert "frame-ancestors" in answer.headers["content-security-policy"]
