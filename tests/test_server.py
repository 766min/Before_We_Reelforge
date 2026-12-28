"""실제 앱에 로그인, 권한 검사, 오류 응답, 화면이 모두 붙어 있는지 확인한다."""

import os
import re
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from reelforge import adoption_api
from reelforge.auth import current_admin
from reelforge.server import ORIGIN, app, create_app
from reelforge.upload_api import MAX_BODY


def test_adoption_api_uses_server_security(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = Mock(return_value=object())
    monkeypatch.setattr(adoption_api, "answer", answer)
    monkeypatch.setattr(adoption_api, "run_status", lambda _: "HELD")
    ready = create_app(adoption=(Mock(), Mock()))
    client = TestClient(ready, base_url=ORIGIN)
    path = "/admin/til-adoptions/run-1"
    body = {"request_id": "request-1", "decision": "approve"}
    assert client.post(path, json=body).status_code == 401
    ready.dependency_overrides[current_admin] = lambda: "admin-1"
    assert client.post(path, json=body, headers={"host": "wrong.test"}).status_code == 400
    assert client.post(path, json=body, headers={"origin": "https://wrong.test"}).status_code == 403
    assert client.post(path, json=body, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert not answer.called
    response = client.post(path, json=body)
    assert response.json() == {"run_status": "HELD"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"
    assert answer.call_args.args[:2] == (
        "run-1",
        {**body, "feedback": "", "reviewer_id": "admin-1", "role": "ADMIN"},
    )


def test_app_connects_login_and_error_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_LOGIN_CLIENT_ID", "")
    client = TestClient(app, base_url=ORIGIN)
    for url in ("/auth/me", "/admin/users"):
        assert client.get(url).status_code == 401
    assert client.post("/auth/login", json={}).json()["code"] == "INVALID_REQUEST"
    response = client.get("/auth/google", follow_redirects=False)
    assert response.headers["location"] == "/?error=unavailable"


@pytest.mark.parametrize(
    ("path", "headers", "status"),
    [
        ("/uploads", {"Content-Length": str(MAX_BODY + 1)}, 413),
        ("/uploads", {"Content-Length": str(MAX_BODY)}, 401),  # 크기는 통과하고 로그인에서 막힌다
        ("/uploads", {}, 411),
        ("/uploads", {"Transfer-Encoding": "chunked"}, 411),
        ("/auth/login", {"Transfer-Encoding": "chunked"}, 411),
    ],
)
def test_body_of_unknown_or_large_size_is_refused(
    path: str, headers: dict[str, str], status: int
) -> None:
    client = TestClient(app, base_url=ORIGIN)
    request = client.build_request("POST", path)
    del request.headers["Content-Length"]  # httpx가 스스로 적는다
    request.headers.update(headers)
    response = client.send(request)
    assert response.status_code == status
    assert response.headers["x-content-type-options"] == "nosniff"
    request.headers["Host"] = "other.test"  # 주소를 크기보다 먼저 본다
    assert client.send(request).status_code == 400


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
