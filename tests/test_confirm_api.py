"""CONFIRM 관리자 조회·응답 API와 Drive 영상 해시 검증 테스트."""

import asyncio
import hashlib
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_graph import VIDEO, Run  # type: ignore[import-not-found]
from test_login import PASSWORD, _join, email  # type: ignore[import-not-found]  # noqa: F401
from test_runs import QUIET, first, on_db, reviewable  # type: ignore[import-not-found]

from adapters import drive, migrate, run_records, users
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, ManualRequiredError
from reelforge import server
from reelforge.auth import COOKIE
from reelforge.confirm_api import confirm_router, drive_video_sha256
from reelforge.graph import Update, run_status
from reelforge.runs import Build, answer, start

LIST = "/admin/confirmations"
VIDEO_BYTES = b"mp4-binary-payload"
VIDEO_SHA256 = hashlib.sha256(VIDEO_BYTES).hexdigest()


def _unit_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    read_drive_sha256: Callable[[str], str] | None = lambda file_id: VIDEO_SHA256,
) -> tuple[FastAPI, dict[str, users.User]]:
    accounts = {
        "user-token": users.User("u-1", "u@example.org", "USER", None, "팀원"),
        "admin-token": users.User("a-1", "a@example.org", "ADMIN", None, "관리자"),
    }
    monkeypatch.setattr(users, "find", accounts.get)
    app = server.create_app(
        extra_routers=(
            confirm_router(
                on_db(Run()),
                QUIET,
                read_drive_sha256=read_drive_sha256,
            ),
        )
    )
    return app, accounts


def test_confirm_endpoints_require_admin_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _unit_app(monkeypatch)
    payload = {
        "request_id": "run-1:S01:0",
        "decision": "not_done",
        "feedback": "확인 결과 아직 올라가지 않았습니다.",
    }
    with TestClient(app, base_url=server.ORIGIN) as client:
        for headers, expected in ((None, 401), ({"Cookie": f"{COOKIE}=user-token"}, 403)):
            assert client.get(LIST, headers=headers).status_code == expected
            assert client.get(f"{LIST}/run-1", headers=headers).status_code == expected
            assert (
                client.post(f"{LIST}/run-1", json=payload, headers=headers).status_code == expected
            )


@pytest.mark.parametrize(
    "body",
    [
        {"request_id": "r:S01:0", "decision": "done", "feedback": "   "},
        {"request_id": "r:S01:0", "decision": "done", "feedback": "확인\x00내용"},
        {"request_id": "r:S01:0", "decision": "done", "feedback": "확인", "sha256": "a" * 64},
        {"request_id": "r:S01:0", "decision": "done", "feedback": "확인", "reviewer_id": "evil"},
        {"request_id": "r:S01:0", "decision": "done", "feedback": "확인", "role": "ADMIN"},
        {
            "request_id": "r:S01:0",
            "decision": "done",
            "feedback": "확인",
            "drive_file_id": "bad\x00id",
        },
        {
            "request_id": "r:S01:0",
            "decision": "done",
            "feedback": "확인",
            "notion_id": "bad\x00id",
        },
    ],
)
def test_confirm_reply_schema_rejects_forbidden_or_invalid_fields(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
) -> None:
    app, _ = _unit_app(monkeypatch)
    with TestClient(app, base_url=server.ORIGIN) as client:
        response = client.post(
            f"{LIST}/run-1",
            json=body,
            headers={"Cookie": f"{COOKIE}=admin-token"},
        )
        assert response.status_code == 422


def _mock_drive_transport(
    monkeypatch: pytest.MonkeyPatch,
    *,
    meta_status: int = 200,
    meta_json: object = None,
    meta_raw: bytes | None = None,
    media_bytes: bytes = VIDEO_BYTES,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=media_bytes)
        if meta_raw is not None:
            return httpx.Response(meta_status, content=meta_raw)
        return httpx.Response(meta_status, json=meta_json)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        drive,
        "api",
        lambda: httpx.AsyncClient(base_url=drive.API, transport=transport),
    )


def test_drive_video_sha256_computes_hash_and_rejects_invalid_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_id in ("", "../secret", "bad id", "bad/id"):
        with pytest.raises(FatalError):
            drive_video_sha256(bad_id)

    _mock_drive_transport(
        monkeypatch,
        meta_json={"id": "file-1", "mimeType": "video/mp4", "trashed": False},
    )
    assert drive_video_sha256("file-1") == VIDEO_SHA256

    _mock_drive_transport(
        monkeypatch,
        meta_json={"id": "file-1", "mimeType": "video/mp4", "trashed": True},
    )
    with pytest.raises(ManualRequiredError):
        drive_video_sha256("file-1")

    for bad_trashed in ({}, {"trashed": None}, {"trashed": "true"}):
        _mock_drive_transport(
            monkeypatch,
            meta_json={"id": "file-1", "mimeType": "video/mp4", **bad_trashed},
        )
        with pytest.raises(ManualRequiredError):
            drive_video_sha256("file-1")

    _mock_drive_transport(
        monkeypatch,
        meta_json={"id": "file-1", "mimeType": "text/plain", "trashed": False},
    )
    with pytest.raises(ManualRequiredError):
        drive_video_sha256("file-1")

    _mock_drive_transport(
        monkeypatch,
        meta_json={"id": "other-id", "mimeType": "video/mp4", "trashed": False},
    )
    with pytest.raises(ManualRequiredError):
        drive_video_sha256("file-1")

    _mock_drive_transport(
        monkeypatch,
        meta_json={"id": "file-1", "mimeType": "video/mp4", "trashed": False},
        media_bytes=b"",
    )
    with pytest.raises(ManualRequiredError):
        drive_video_sha256("file-1")

    _mock_drive_transport(monkeypatch, meta_raw=b"not-json")
    with pytest.raises(ManualRequiredError):
        drive_video_sha256("file-1")


def test_drive_video_sha256_works_with_real_drive_api_and_inside_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=VIDEO_BYTES)
        return httpx.Response(
            200,
            json={"id": "file-real-1", "mimeType": "video/mp4", "trashed": False},
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(drive, "access_token", lambda: "test-drive-token")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=transport, **kwargs),
    )

    async def call_from_loop() -> str:
        return drive_video_sha256("file-real-1")

    assert asyncio.run(call_from_loop()) == VIDEO_SHA256
    assert len(seen) == 2
    assert all(req.headers["authorization"] == "Bearer test-drive-token" for req in seen)
    assert all(req.url.host == "www.googleapis.com" for req in seen)
    assert seen[0].url.params["fields"] == "id,mimeType,trashed"
    assert seen[0].url.params["supportsAllDrives"] == "true"
    assert seen[1].url.params["alt"] == "media"
    assert seen[1].url.params["supportsAllDrives"] == "true"


@pytest.fixture
def pg_env(made_runs: list[str], email: str) -> Iterator[tuple[str, str]]:  # noqa: F811
    migrate.run()
    base = "bef37c_" + os.urandom(4).hex()
    other = base + "_other"
    made_runs.extend([base, other])
    _join(email, "ADMIN")
    with reviewable(base):
        yield base, email
    for rid in (base, other):
        with open_run(rid) as saver:
            saver.delete_thread(rid)


def _client_for(
    build: Build,
    email_addr: str,
    *,
    read_drive_sha256: Callable[[str], str] | None = lambda file_id: f"{1:064x}",
    confirm_cleanup: Callable[[Any], None] | None = None,
) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(
        confirm_router(
            build,
            QUIET,
            read_drive_sha256=read_drive_sha256,
            confirm_cleanup=confirm_cleanup,
        )
    )
    token = users.login(email_addr, PASSWORD, "")
    return TestClient(app, cookies={COOKIE: token or ""})


def _manual_error(message: str) -> Callable[[Any], Update]:
    def fail(s: Any) -> Update:
        raise ManualRequiredError(message)

    return fail


def _start_to_confirm(run_id: str, build: Build) -> Any:
    waiting = start(first(run_id), build, QUIET)
    req_id = waiting.interrupts[0].value["request_id"]
    return answer(
        run_id,
        {"request_id": req_id, "decision": "approve", "reviewer_id": "u1", "role": "ADMIN"},
        build,
        QUIET,
    )


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_confirm_list_and_detail_only_include_confirm_requests(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    other_id = run_id + "_other"
    confirm_run = Run(S01=_manual_error("Drive 응답 불명"))
    non_confirm_run = Run(M02=_manual_error("렌더링 수동 확인 필요"))

    _start_to_confirm(run_id, on_db(confirm_run))
    with pytest.raises(ManualRequiredError):
        start(first(other_id), on_db(non_confirm_run), QUIET)

    client = _client_for(on_db(confirm_run), email_addr)
    listed = client.get(LIST)
    assert listed.status_code == 200
    rows = {row["run_id"]: row for row in listed.json()}
    assert run_id in rows
    assert other_id not in rows
    assert rows[run_id]["working"] is False
    assert rows[run_id]["status"] == "MANUAL_REQUIRED"
    assert rows[run_id]["request"] == {
        "request_id": f"{run_id}:S01:1",
        "node": "S01",
        "reason": "Drive 응답 불명",
        "needs": "drive_file_id",
        "error": "",
    }

    with open_run(run_id):
        detail = client.get(f"{LIST}/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["working"] is True

    other_detail = client.get(f"{LIST}/{other_id}")
    assert other_detail.status_code == 200
    assert other_detail.json()["request"] is None
    assert client.get(f"{LIST}/missing-run-id").status_code == 404


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_s01_done_verifies_drive_sha256_and_advances_to_s02(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    s01_calls = 0

    def flaky_s01(s: Any) -> Update:
        nonlocal s01_calls
        s01_calls += 1
        raise ManualRequiredError("S01 타임아웃")

    run = Run(S01=flaky_s01)
    build = on_db(run)
    snap = _start_to_confirm(run_id, build)
    expected_sha = snap.values["preview_sha256"]
    req_id = snap.interrupts[0].value["request_id"]

    # 해시 불일치 -> 409, 상태 변경 없음
    bad_client = _client_for(build, email_addr, read_drive_sha256=lambda fid: "f" * 64)
    mismatch = bad_client.post(
        f"{LIST}/{run_id}",
        json={
            "request_id": req_id,
            "decision": "done",
            "feedback": "Drive 폴더에서 파일 확인",
            "drive_file_id": "drv-123",
        },
    )
    assert mismatch.status_code == 409

    # 잘못된 request_id, not_done, 외부 ID 오류는 Drive 해시 조회 전에 거절한다
    drive_calls: list[str] = []

    def tracking_sha(fid: str) -> str:
        drive_calls.append(fid)
        return str(expected_sha)

    tracked_client = _client_for(build, email_addr, read_drive_sha256=tracking_sha)
    assert (
        tracked_client.post(
            f"{LIST}/{run_id}",
            json={
                "request_id": f"{run_id}:S01:99",
                "decision": "done",
                "feedback": "Drive 확인",
                "drive_file_id": "drv-123",
            },
        ).status_code
        == 409
    )
    assert (
        tracked_client.post(
            f"{LIST}/{run_id}",
            json={
                "request_id": req_id,
                "decision": "done",
                "feedback": "Drive 확인",
                "drive_file_id": "drv-123",
                "notion_id": "n-extra",
            },
        ).status_code
        == 422
    )
    assert drive_calls == []

    # 아직 같은 CONFIRM 요청에 머물러 있음
    good_client = _client_for(build, email_addr, read_drive_sha256=lambda fid: expected_sha)
    assert good_client.get(f"{LIST}/{run_id}").json()["request"]["request_id"] == req_id

    # read_drive_sha256가 None이면 503
    no_hash_client = _client_for(build, email_addr, read_drive_sha256=None)
    assert (
        no_hash_client.post(
            f"{LIST}/{run_id}",
            json={
                "request_id": req_id,
                "decision": "done",
                "feedback": "Drive 확인",
                "drive_file_id": "drv-123",
            },
        ).status_code
        == 503
    )

    # 해시 일치 -> S02부터 끝까지 진행 (B01, V01, F01 포함)
    ok = good_client.post(
        f"{LIST}/{run_id}",
        json={
            "request_id": req_id,
            "decision": "done",
            "feedback": "Drive 폴더에서 video-v001.mp4 확인",
            "drive_file_id": "drv-123",
        },
    )
    assert ok.status_code == 200
    assert ok.json() == {"run_id": run_id, "run_status": "PUBLISHED", "request": None}
    assert s01_calls == 1
    assert "S02" in run.calls and "B01" in run.calls


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_s01_not_done_retries_s01_and_s02_done_proceeds_to_b01(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    s01_calls = 0
    s02_calls = 0

    def s01(s: Any) -> Update:
        nonlocal s01_calls
        s01_calls += 1
        if s01_calls == 1:
            raise ManualRequiredError("S01 결과 모름")
        return {"drive_file_id": "drv-retried"}

    def s02(s: Any) -> Update:
        nonlocal s02_calls
        s02_calls += 1
        raise ManualRequiredError("S02 결과 모름")

    run = Run(S01=s01, S02=s02)
    build = on_db(run)
    snap = _start_to_confirm(run_id, build)
    req_s01 = snap.interrupts[0].value["request_id"]
    client = _client_for(build, email_addr)

    # not_done에 외부 ID를 넣으면 422
    assert (
        client.post(
            f"{LIST}/{run_id}",
            json={
                "request_id": req_s01,
                "decision": "not_done",
                "feedback": "없음",
                "drive_file_id": "drv-1",
            },
        ).status_code
        == 422
    )

    # S01 not_done -> S01 재시도 후 S02 CONFIRM에서 멈춤
    retried = client.post(
        f"{LIST}/{run_id}",
        json={"request_id": req_s01, "decision": "not_done", "feedback": "Drive에 파일 없음"},
    )
    assert retried.status_code == 200
    assert retried.json()["run_status"] == "MANUAL_REQUIRED"
    req_s02 = retried.json()["request"]
    assert req_s02["node"] == "S02"
    assert req_s02["needs"] == "notion_id"
    assert s01_calls == 2 and s02_calls == 1

    # S02 done에 notion_id 누락 또는 drive_file_id 혼입 -> 422
    for invalid in (
        {"request_id": req_s02["request_id"], "decision": "done", "feedback": "확인"},
        {
            "request_id": req_s02["request_id"],
            "decision": "done",
            "feedback": "확인",
            "drive_file_id": "drv-wrong",
        },
        {
            "request_id": req_s02["request_id"],
            "decision": "done",
            "feedback": "확인",
            "notion_id": "n-1",
            "drive_file_id": "drv-wrong",
        },
    ):
        assert client.post(f"{LIST}/{run_id}", json=invalid).status_code == 422

    # S02 done with notion_id -> B01로 진행해 PUBLISHED
    done = client.post(
        f"{LIST}/{run_id}",
        json={
            "request_id": req_s02["request_id"],
            "decision": "done",
            "feedback": "Notion 페이지 생성 확인",
            "notion_id": "notion-page-1",
        },
    )
    assert done.status_code == 200
    assert done.json() == {"run_id": run_id, "run_status": "PUBLISHED", "request": None}
    assert "B01" in run.calls


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_f01_done_without_id_and_stale_or_concurrent_race_returns_409(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    run = Run(F01=_manual_error("F01 Notion 업데이트 불명"))
    build = on_db(run)
    snap = _start_to_confirm(run_id, build)
    req = snap.interrupts[0].value
    assert req["node"] == "F01" and req["needs"] == ""
    client = _client_for(build, email_addr)

    # F01은 외부 ID가 들어가면 422
    assert (
        client.post(
            f"{LIST}/{run_id}",
            json={
                "request_id": req["request_id"],
                "decision": "done",
                "feedback": "완료 확인",
                "notion_id": "extra-id",
            },
        ).status_code
        == 422
    )

    # 없는 실행 -> 404, 틀린 request_id -> 409
    assert (
        client.post(
            f"{LIST}/no-such-run",
            json={"request_id": req["request_id"], "decision": "done", "feedback": "확인"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{LIST}/{run_id}",
            json={"request_id": f"{run_id}:F01:99", "decision": "done", "feedback": "확인"},
        ).status_code
        == 409
    )

    # 동시 요청 시 1건만 200(PUBLISHED), 나머지는 409(또는 경합 중 재시도 후 409)
    def post_once(_: int) -> int:
        res = _client_for(build, email_addr).post(
            f"{LIST}/{run_id}",
            json={
                "request_id": req["request_id"],
                "decision": "done",
                "feedback": "최종 반영 확인",
            },
        )
        return res.status_code

    with ThreadPoolExecutor(3) as pool:
        statuses = list(pool.map(post_once, range(3)))
    assert statuses.count(200) == 1
    assert all(code in (200, 409, 503) for code in statuses)

    # 이미 끝난 뒤 다시 보내면 409
    stale = client.post(
        f"{LIST}/{run_id}",
        json={"request_id": req["request_id"], "decision": "done", "feedback": "중복 요청"},
    )
    assert stale.status_code == 409
    with open_run(run_id) as saver:
        after = build(saver).get_state({"configurable": {"thread_id": run_id}})
    assert run_status(after) == "PUBLISHED"
    assert VIDEO["video_id"] == after.values["video_id"]


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_c01_done_without_external_id_finishes_run(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    run = Run(
        B01=lambda s: {"buffer_post_id": "", "publication": "FAILED"},
        X01=lambda s: {"publication": "FAILED", "cleanup_verified": True},
        C01=_manual_error("C01 정리 결과 불명"),
    )
    build = on_db(run)
    snap = _start_to_confirm(run_id, build)
    req = snap.interrupts[0].value
    assert req["node"] == "C01" and req["needs"] == ""

    client = _client_for(build, email_addr, confirm_cleanup=lambda _: None)
    assert (
        client.post(
            f"{LIST}/{run_id}",
            json={
                "request_id": req["request_id"],
                "decision": "done",
                "feedback": "정리 확인",
                "drive_file_id": "extra-drv",
            },
        ).status_code
        == 422
    )
    done = client.post(
        f"{LIST}/{run_id}",
        json={
            "request_id": req["request_id"],
            "decision": "done",
            "feedback": "Drive와 Notion 정리 완료 확인",
        },
    )
    assert done.status_code == 200
    assert done.json() == {"run_id": run_id, "run_status": "COMPENSATED", "request": None}


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_c01_done_requires_cleanup_verifier_and_maps_manual_error_to_409(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    run = Run(
        B01=lambda s: {"buffer_post_id": "", "publication": "FAILED"},
        X01=lambda s: {"publication": "FAILED", "cleanup_verified": True},
        C01=_manual_error("C01 정리 결과 불명"),
    )
    build = on_db(run)
    snap = _start_to_confirm(run_id, build)
    req_id = snap.interrupts[0].value["request_id"]
    payload = {
        "request_id": req_id,
        "decision": "done",
        "feedback": "서버 파일 삭제 확인",
    }

    missing_verifier = _client_for(build, email_addr, confirm_cleanup=None)
    assert missing_verifier.post(f"{LIST}/{run_id}", json=payload).status_code == 503

    def reject(state: Any) -> None:
        raise ManualRequiredError("정리 대상 경로에 파일이 남아 있습니다.")

    rejected_client = _client_for(build, email_addr, confirm_cleanup=reject)
    rejected = rejected_client.post(f"{LIST}/{run_id}", json=payload)
    assert rejected.status_code == 409

    with open_run(run_id) as saver:
        after = build(saver).get_state({"configurable": {"thread_id": run_id}})
    assert run_status(after) == "MANUAL_REQUIRED"
    assert after.interrupts[0].value["request_id"] == req_id
    assert after.values["answers"] == snap.values["answers"]


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_config_rev_mismatch_propagates_500_fatal(
    pg_env: tuple[str, str],
) -> None:
    run_id, email_addr = pg_env
    run = Run(F01=_manual_error("F01 불명"))
    snap = _start_to_confirm(run_id, on_db(run))
    req_id = snap.interrupts[0].value["request_id"]

    def mismatched_build(saver: Any) -> Any:
        return run.app.builder.compile(checkpointer=saver).with_config(
            {"metadata": {"config_rev": "999"}}
        )

    client = _client_for(mismatched_build, email_addr)
    res = client.post(
        f"{LIST}/{run_id}",
        json={"request_id": req_id, "decision": "done", "feedback": "확인"},
    )
    assert res.status_code == 500
    assert res.json()["code"] == "FATAL"


def _log_out(email_addr: str, token: str) -> None:
    users.logout(token)


def _demote(email_addr: str, token: str) -> None:
    with connect() as conn:
        conn.execute("update users set role = 'USER' where email = %s", (email_addr,))


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
@pytest.mark.parametrize(("revoke", "expected"), [(_log_out, 401), (_demote, 403)])
@pytest.mark.parametrize("when", ["hashing", "opening"])
def test_admin_revoked_while_confirming_cannot_answer(
    pg_env: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    revoke: Callable[[str, str], None],
    expected: int,
    when: str,
) -> None:
    """해시를 읽는 동안이나 실행을 여는 사이에 권한을 잃으면 답도 다음 노드도 남지 않는다."""
    run_id, email_addr = pg_env
    run = Run(S01=_manual_error("S01 결과 모름"))
    build = on_db(run)
    snap = _start_to_confirm(run_id, build)
    run.calls.clear()
    before, events = run_records.get_run(run_id), run_records.read(run_id)
    hashed: list[str] = []

    def read_hash(file_id: str) -> str:
        hashed.append(file_id)
        if when == "hashing":
            revoke(email_addr, token)
        return str(snap.values["preview_sha256"])

    client = _client_for(build, email_addr, read_drive_sha256=read_hash)
    token = client.cookies[COOKIE]
    if when == "opening":
        real = open_run

        def revoked_open(run_id: str) -> Any:
            revoke(email_addr, token)
            return real(run_id)

        monkeypatch.setattr("reelforge.runs.open_run", revoked_open)
    response = client.post(
        f"{LIST}/{run_id}",
        json={
            "request_id": snap.interrupts[0].value["request_id"],
            "decision": "done",
            "feedback": "Drive에서 확인",
            "drive_file_id": "drv-1",
        },
    )
    assert response.status_code == expected
    assert hashed == ["drv-1"]
    assert run.calls == []
    assert run_records.get_run(run_id) == before
    assert run_records.read(run_id) == events
    with open_run(run_id) as saver:
        after = build(saver).get_state({"configurable": {"thread_id": run_id}})
    assert after.values["answers"] == snap.values["answers"]
    assert after.interrupts[0].value == snap.interrupts[0].value


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
@pytest.mark.parametrize("detail", [False, True])
def test_admin_revoked_while_reading_sees_nothing(pg_env: tuple[str, str], detail: bool) -> None:
    run_id, email_addr = pg_env
    build = on_db(Run(S01=_manual_error("S01 결과 모름")))
    _start_to_confirm(run_id, build)

    def revoking_build(saver: Any) -> Any:
        _demote(email_addr, "")
        return build(saver)

    client = _client_for(revoking_build, email_addr)
    response = client.get(f"{LIST}/{run_id}" if detail else LIST)
    assert response.status_code == 403
    assert "S01" not in response.text
