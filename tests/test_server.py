"""실제 앱에 로그인, 권한 검사, 오류 응답, 화면이 모두 붙어 있는지 확인한다."""

import os
import re

import pytest
from fastapi.testclient import TestClient

from reelforge.server import app
from reelforge.upload_api import MAX_BODY


def test_app_connects_login_and_error_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "")
    client = TestClient(app)
    for url in ("/auth/me", "/admin/users"):
        assert client.get(url).status_code == 401
    assert client.post("/auth/login", json={}).json()["code"] == "INVALID_REQUEST"
    response = client.get("/auth/google", follow_redirects=False)
    assert response.headers["location"] == "/?error=unavailable"


def test_large_body_is_refused_before_it_is_read() -> None:
    client = TestClient(app)
    for headers in ({"Content-Length": str(MAX_BODY + 1)}, {"Transfer-Encoding": "chunked"}):
        assert client.post("/uploads", headers=headers).status_code == 413
    assert client.post("/uploads", headers={"Content-Length": str(MAX_BODY)}).status_code != 413


@pytest.mark.skipif("CI" not in os.environ, reason="화면을 만들어야 한다 (npm run build)")
def test_app_serves_the_built_screen() -> None:
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200
    files = set(re.findall(r'"(/_next/[^"]+\.(?:js|css))"', page.text))
    assert files and all(client.get(file).status_code == 200 for file in files)
