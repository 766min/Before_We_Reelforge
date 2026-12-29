"""create_graph_app 조립과 FastAPI 다중 router lifespan 동작 검증."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from test_graph import Run, checked  # type: ignore[import-not-found]
from test_login import PASSWORD, _join, email  # type: ignore[import-not-found]  # noqa: F401
from test_runs import QUIET, first, on_db, reviewable  # type: ignore[import-not-found]

from adapters import migrate, settings, users
from adapters.checkpoint import open_run
from ports.files import DocumentKind, Sharing, VideoFolder
from reelforge import publication_schedule, schedule
from reelforge.adoption_node import Evidence
from reelforge.auth import COOKIE
from reelforge.contracts.documents import DocumentRef
from reelforge.publication_schedule import PublicationCheckSchedule
from reelforge.refine_node import RawTopic
from reelforge.runs import start
from reelforge.schedule import ScanSchedule
from reelforge.server import ORIGIN
from reelforge.server_wiring import GraphAppConfig, create_graph_app
from reelforge.state import State


class _FakeFiles:
    def read_til(self, file_id: str, sha256: str, sharing: Sharing) -> str:
        return ""

    def new_file_id(self) -> str:
        return "file-1"

    def save_document(
        self,
        content: bytes,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        return None

    def check_document(
        self,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        return None

    def read_document(
        self, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> bytes:
        return b""

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        return "video-1"

    def move_video(
        self, file_id: str, sha256: str, run_id: str, version: int, folder: VideoFolder
    ) -> None:
        return None

    def trash_video(self, file_id: str, sha256: str, run_id: str, version: int) -> None:
        return None


def _fake_read(run_id: str, ref: DocumentRef) -> Evidence | None:
    return None


def _fake_load(state: State) -> RawTopic:
    raise RuntimeError("unused")


def _route_paths(routes: list[Any], prefix: str = "") -> set[str]:
    paths: set[str] = set()
    for route in routes:
        if (path := getattr(route, "path", None)) is not None:
            paths.add(prefix + path)
        if (sub := getattr(route, "original_router", None)) is not None:
            ctx = getattr(route, "include_context", None)
            sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
            paths.update(_route_paths(sub.routes, sub_prefix))
    return paths


def test_create_graph_app_mounts_all_routers_and_starts_stops_both_schedulers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts = {
        "admin-token": users.User("a-1", "a@example.org", "ADMIN", None, "관리자"),
        "user-token": users.User("u-1", "u@example.org", "USER", None, "팀원"),
    }
    monkeypatch.setattr(users, "find", accounts.get)
    monkeypatch.setattr(settings, "read", lambda key: None)
    monkeypatch.delenv("SCAN_CRON", raising=False)

    events: list[str] = []
    scan_instances: list[ScanSchedule] = []
    pub_instances: list[PublicationCheckSchedule] = []

    orig_scan_start = ScanSchedule.start
    orig_scan_stop = ScanSchedule.stop
    orig_pub_start = PublicationCheckSchedule.start
    orig_pub_stop = PublicationCheckSchedule.stop

    def track_scan_start(self: ScanSchedule) -> None:
        scan_instances.append(self)
        events.append("scan:start")
        orig_scan_start(self)

    def track_scan_stop(self: ScanSchedule) -> None:
        events.append("scan:stop")
        orig_scan_stop(self)

    def track_pub_start(self: PublicationCheckSchedule) -> None:
        pub_instances.append(self)
        events.append("pub:start")
        orig_pub_start(self)

    def track_pub_stop(self: PublicationCheckSchedule) -> None:
        events.append("pub:stop")
        orig_pub_stop(self)

    monkeypatch.setattr(ScanSchedule, "start", track_scan_start)
    monkeypatch.setattr(ScanSchedule, "stop", track_scan_stop)
    monkeypatch.setattr(PublicationCheckSchedule, "start", track_pub_start)
    monkeypatch.setattr(PublicationCheckSchedule, "stop", track_pub_stop)

    extra = APIRouter()

    @extra.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    config = GraphAppConfig(
        files=_FakeFiles(),
        build=on_db(Run()),
        notifier=QUIET,
        scheduled_run=lambda: None,
        adoption_view=(_fake_read, _fake_load),
        read_drive_sha256=lambda file_id: "0" * 64,
        publication_check_interval=30,
        extra_routers=(extra,),
    )
    app = create_graph_app(config)

    paths = _route_paths(app.routes)
    assert "/uploads" in paths
    assert "/admin/schedule" in paths
    assert "/admin/confirmations" in paths
    assert "/admin/confirmations/{run_id}" in paths
    assert "/admin/publications/schedule" in paths
    assert "/admin/til-adoptions" in paths
    assert "/admin/til-adoptions/{run_id}/texts" in paths
    assert "/healthz" in paths

    with TestClient(app, base_url=ORIGIN) as client:
        assert "scan:start" in events
        assert "pub:start" in events
        assert len(scan_instances) == 1 and len(pub_instances) == 1
        assert scan_instances[0]._scheduler.running is True
        assert pub_instances[0]._scheduler.running is True

        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/uploads/topics").status_code == 401
        assert client.get("/admin/confirmations").status_code == 401
        assert (
            client.get(
                "/admin/publications/schedule",
                headers={"Cookie": f"{COOKIE}=user-token"},
            ).status_code
            == 403
        )

        admin_headers = {"Cookie": f"{COOKIE}=admin-token"}
        sched = client.get("/admin/schedule", headers=admin_headers)
        assert sched.status_code == 200
        assert sched.headers["cache-control"] == "no-store"
        assert sched.json()["applied"] == "0 0 * * *"
        assert sched.json()["next_run_at"] is not None

        pub = client.get("/admin/publications/schedule", headers=admin_headers)
        assert pub.status_code == 200
        assert pub.headers["cache-control"] == "no-store"
        assert pub.json()["running"] is True
        assert pub.json()["interval_seconds"] == 30
        assert pub.json()["next_run_at"] is not None

    assert "scan:stop" in events
    assert "pub:stop" in events
    assert scan_instances[0]._scheduler.running is False
    assert pub_instances[0]._scheduler.running is False


def test_create_graph_app_without_optional_routers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule, "ScanSchedule", ScanSchedule)
    monkeypatch.setattr(publication_schedule, "PublicationCheckSchedule", PublicationCheckSchedule)
    config = GraphAppConfig(
        files=_FakeFiles(),
        build=on_db(Run()),
        notifier=QUIET,
    )
    app = create_graph_app(config)
    paths = _route_paths(app.routes)
    assert "/admin/confirmations" in paths
    assert "/admin/publications/schedule" in paths
    assert "/admin/schedule" not in paths
    assert "/admin/til-adoptions" not in paths
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/admin/schedule").status_code == 404
        assert client.get("/admin/til-adoptions").status_code == 404


@pytest.fixture
def pg_wired(made_runs: list[str], email: str) -> Iterator[tuple[str, str]]:  # noqa: F811
    migrate.run()
    run_id = "bef37w_" + os.urandom(4).hex()
    made_runs.append(run_id)
    _join(email, "ADMIN")
    with reviewable(run_id):
        yield run_id, email
    with open_run(run_id) as saver:
        saver.delete_thread(run_id)


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_create_graph_app_serves_confirmations_and_adoptions_on_real_db(
    pg_wired: tuple[str, str],
) -> None:
    run_id, email_addr = pg_wired
    run = Run()
    build = on_db(run)
    start(first(run_id), build, QUIET)

    app = create_graph_app(
        GraphAppConfig(
            files=_FakeFiles(),
            build=build,
            notifier=QUIET,
            scheduled_run=lambda: None,
            adoption_view=(_fake_read, _fake_load),
            read_drive_sha256=lambda file_id: "0" * 64,
        )
    )
    token = users.login(email_addr, PASSWORD, "")
    with TestClient(app, base_url=ORIGIN, cookies={COOKIE: token or ""}) as client:
        for path in (
            "/admin/schedule",
            "/admin/publications/schedule",
            "/admin/confirmations",
            f"/admin/confirmations/{run_id}",
            "/admin/til-adoptions",
        ):
            res = client.get(path)
            assert res.status_code == 200
            assert res.headers["cache-control"] == "no-store"


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_create_graph_app_reads_and_answers_h00_then_resumes(pg_wired: tuple[str, str]) -> None:
    """조립한 앱 하나에서 H00 요청을 읽고, 그 요청 번호로 답하면 실행이 이어진다."""
    run_id, email_addr = pg_wired
    run = Run(
        check_adoption=lambda s: checked("ADOPTED" if s.get("answers") else "ASK", "확인 필요")
    )
    build = on_db(run)
    start(first(run_id), build, QUIET)
    run.calls.clear()
    app = create_graph_app(
        GraphAppConfig(
            files=_FakeFiles(),
            build=build,
            notifier=QUIET,
            adoption_view=(_fake_read, _fake_load),
        )
    )
    path = f"/admin/til-adoptions/{run_id}"
    with TestClient(app, base_url=ORIGIN) as visitor:
        assert (
            visitor.post(path, json={"request_id": "x", "decision": "approve"}).status_code == 401
        )

    token = users.login(email_addr, PASSWORD, "")
    with TestClient(app, base_url=ORIGIN, cookies={COOKIE: token or ""}) as client:
        listed = client.get("/admin/til-adoptions")
        assert listed.status_code == 200
        waiting = next(row for row in listed.json() if row["run_id"] == run_id)
        body = {"request_id": waiting["request_id"], "decision": "approve"}

        assert client.post(path, json=body | {"request_id": "other"}).status_code == 409
        assert run.calls == []

        answered = client.post(path, json=body)
        assert answered.status_code == 200
        assert answered.json() == {"run_status": "PENDING_APPROVAL"}
        assert "P04" in run.calls
        assert run_id not in {row["run_id"] for row in client.get("/admin/til-adoptions").json()}
        assert client.post(path, json=body).status_code == 409
