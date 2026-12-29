"""실제 앱에 로그인, 권한 검사, 오류 응답, 화면이 모두 붙어 있는지 확인한다."""

import os
import re
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import migrate, run_records, settings, users
from adapters.checkpoint import open_run
from adapters.db import connect
from reelforge import adoption_api, schedule
from reelforge.auth import COOKIE, current_admin
from reelforge.schedule import ScanSchedule
from reelforge.server import ORIGIN, app, create_app
from reelforge.til_runner import (
    BatchSummary,
    TilBatchRunner,
    TopicBatch,
    batch_dedup_key,
    lookup_recorded_run,
)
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


def test_default_app_does_not_mount_schedule_router() -> None:
    with TestClient(create_app(), base_url=ORIGIN) as client:
        assert client.get("/admin/schedule").status_code == 404
        assert client.put("/admin/schedule", json={"scan_cron": "0 6 * * *"}).status_code == 404


def test_create_app_protects_schedule_router(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: dict[str, str] = {}
    accounts = {
        "user-token": users.User("u-1", "u@example.org", "USER", None, "팀원"),
        "admin-token": users.User("a-1", "a@example.org", "ADMIN", None, "관리자"),
    }

    def write(key: str, value: str, updated_by: str) -> None:
        rows.update({key: value, "updated_by": updated_by})

    monkeypatch.setattr(settings, "read", rows.get)
    monkeypatch.setattr(settings, "write", write)
    monkeypatch.setattr(users, "find", accounts.get)
    monkeypatch.delenv("SCAN_CRON", raising=False)

    with TestClient(create_app(scheduled_run=lambda: None), base_url=ORIGIN) as client:
        assert client.get("/admin/schedule").status_code == 401
        assert client.put("/admin/schedule", json={"scan_cron": "0 6 * * *"}).status_code == 401

        user_headers = {"Cookie": f"{COOKIE}=user-token"}
        assert client.get("/admin/schedule", headers=user_headers).status_code == 403
        assert (
            client.put(
                "/admin/schedule", json={"scan_cron": "0 6 * * *"}, headers=user_headers
            ).status_code
            == 403
        )

        admin_headers = {"Cookie": f"{COOKIE}=admin-token"}
        shown = client.get("/admin/schedule", headers=admin_headers)
        assert shown.status_code == 200
        assert shown.headers["cache-control"] == "no-store"
        assert shown.json()["applied"] == "0 0 * * *"

        assert (
            client.get(
                "/admin/schedule", headers={**admin_headers, "Host": "other.test"}
            ).status_code
            == 400
        )
        assert (
            client.put(
                "/admin/schedule",
                json={"scan_cron": "0 6 * * *"},
                headers={**admin_headers, "Origin": "https://wrong.test"},
            ).status_code
            == 403
        )

        changed = client.put(
            "/admin/schedule",
            json={"scan_cron": "0 6 * * *"},
            headers={**admin_headers, "Origin": ORIGIN},
        )
        assert changed.status_code == 200
        assert changed.headers["cache-control"] == "no-store"
        assert changed.json()["applied"] == "0 6 * * *"
        assert rows["scan_cron"] == "0 6 * * *"
        assert rows["updated_by"] == "a-1"


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_schedule_runner_records_and_skips_on_real_db(
    monkeypatch: pytest.MonkeyPatch, made_runs: list[str]
) -> None:
    migrate.run()
    config_rev = "cfg-e2e-" + os.urandom(4).hex()
    refs = ("upload/S01@r1",)
    run_id = batch_dedup_key("topic-e2e", refs, config_rev)[:32]
    made_runs.append(run_id)
    setting_keys = ("scan_cron", "scan_last_run")

    with connect() as conn:
        prior_settings: list[tuple[Any, ...]] = conn.execute(
            "select key, value, updated_by, updated_at from app_settings where key = any(%s)",
            (list(setting_keys),),
        ).fetchall()
        conn.execute("delete from app_settings where key = any(%s)", (list(setting_keys),))

    class _Quiet:
        def send(self, text: str) -> None:
            pass

    run = Run((80, 59, 58))
    summaries: list[BatchSummary] = []
    runner = TilBatchRunner(
        discover=lambda: (TopicBatch("topic-e2e", refs),),
        build=lambda saver: run.app.builder.compile(checkpointer=saver),
        notifier=_Quiet(),
        config_rev=config_rev,
        find_existing=lookup_recorded_run,
    )

    def scheduled_run() -> BatchSummary:
        summary = runner()
        summaries.append(summary)
        return summary

    slots = iter(["2026-12-26T00:00:00+09:00", "2026-12-27T00:00:00+09:00"])
    monkeypatch.delenv("SCAN_CRON", raising=False)
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: next(slots))
    scan = ScanSchedule(scheduled_run)
    try:
        scan._fire("0 0 * * *")
        calls = list(run.calls)
        record = run_records.get_run(run_id)
        listed_ids = [item.run_id for item in run_records.list_runs(limit=50)]
        scan._fire("0 0 * * *")
    finally:
        with open_run(run_id) as saver:
            saver.delete_thread(run_id)
        with connect() as conn:
            conn.execute("delete from app_settings where key = any(%s)", (list(setting_keys),))
            for row in prior_settings:
                conn.execute(
                    "insert into app_settings (key, value, updated_by, updated_at)"
                    " values (%s, %s, %s, %s)",
                    row,
                )

    assert record is not None
    assert (record.run_id, record.thread_id, record.status) == (run_id, run_id, "PENDING_APPROVAL")
    assert run_id in listed_ids
    assert summaries[0].started_count == 1
    assert summaries[0].outcomes[0].run_id == run_id
    assert summaries[1].skipped_count == 1
    assert summaries[1].outcomes[0].status == "SKIPPED"
    assert summaries[1].outcomes[0].run_id == run_id
    assert summaries[1].outcomes[0].run_status == "PENDING_APPROVAL"
    assert summaries[1].outcomes[0].needs_recovery is False
    assert run.calls == calls
