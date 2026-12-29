"""X01·C01 운영 연결, C01 CONFIRM=done 검증, /admin/recovery API를 PG16으로 검증한다."""

import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from json import dumps
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.runnables import RunnableConfig
from test_pipeline import Silent  # type: ignore[import-not-found]
from test_pipeline import world as world
from test_production_pipeline import (  # type: ignore[import-not-found]
    Studio,
    _build,
    _soon,
    _til,
)
from test_production_pipeline import studio as studio

from adapters import run_records, users, videos
from adapters.checkpoint import open_locked, open_run
from adapters.db import connect
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, ManualRequiredError
from ports.publisher import PostResult
from reelforge import runs
from reelforge.auth import COOKIE
from reelforge.cleanup import _target_key
from reelforge.confirm_api import confirm_router
from reelforge.graph import run_status
from reelforge.recovery_api import recovery_router
from reelforge.recovery_nodes import _CLEANUP_PREFIX
from reelforge.recovery_wiring import PrivateVideoStorage
from reelforge.runs import Build, answer

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
REEL = "https://www.instagram.com/reel/Recovery123/"


def _build_with_cleanup(studio: Studio, *, cleanup_enabled: bool = False) -> Build:
    w = studio.world
    til = _til(w.files, w.author, w.evaluator, studio.folder, studio.allow_decider)
    return cast(Build, _build(til, studio.outside, studio.folder, cleanup_enabled=cleanup_enabled))


def _private_video(studio: Studio) -> Path:
    root = Path(studio.folder / "videos").resolve()
    run_dir = root / studio.run_id
    mp4: Path = run_dir / "video-v001.mp4"
    root.chmod(0o700)
    run_dir.chmod(0o700)
    mp4.chmod(0o600)
    return mp4


def _approve_with_build(studio: Studio, build: Build, waiting: Any = None) -> Any:
    if waiting is None:
        waiting = studio.made()
    req = waiting.interrupts[0].value
    reply = studio.world.reply(req, "approve")
    reply |= {"reviewer_id": studio.run_id, "publish_at": _soon()}
    return answer(studio.run_id, reply, build, Silent())


def _reject_before_creation(studio: Studio, *, cleanup_enabled: bool) -> tuple[Build, Path]:
    waiting = studio.made()
    mp4 = _private_video(studio)
    original_schedule = studio.outside.schedule

    def fail_before_create(
        video: Path, digest: str, caption: str, channel_id: str, at: datetime, **kw: Any
    ) -> str:
        kw["before_create"]()
        studio.outside.booked.append(at)
        raise FatalError("생성 전 거절")

    studio.outside.schedule = fail_before_create
    build = _build_with_cleanup(studio, cleanup_enabled=cleanup_enabled)
    try:
        _approve_with_build(studio, build, waiting)
    finally:
        studio.outside.schedule = original_schedule
    return build, mp4


def _admin_client(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
    build: Build,
    *,
    cleanup_enabled: bool = False,
    publisher: Any = None,
    role: str = "ADMIN",
) -> TestClient:
    account = users.User(studio.run_id, f"{studio.run_id}@example.org", role, None, "테스터")  # type: ignore[arg-type]
    monkeypatch.setattr(users, "find", {"tok": account}.get)
    storage = PrivateVideoStorage((studio.folder / "videos").resolve(), cleanup_enabled)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(confirm_router(build, Silent(), confirm_cleanup=storage.confirm_cleanup))
    app.include_router(
        recovery_router(
            build,
            Silent(),
            publisher=studio.outside if publisher is None else publisher,
        )
    )
    return TestClient(app, cookies={COOKIE: "tok"})


def _cleanup_event_node(studio: Studio, approval: str, mp4: Path) -> str:
    identity = sha256(dumps([approval, str(mp4)]).encode()).hexdigest()
    return f"{_CLEANUP_PREFIX}{identity}"


def _lose_booking_after_done(studio: Studio, monkeypatch: pytest.MonkeyPatch) -> None:
    real_save = videos.save_publication

    def save_once_unknown(
        request: Any,
        status: videos.Status,
        *,
        buffer_post_id: str | None = None,
        published_at: datetime | None = None,
        permalink: str | None = None,
    ) -> videos.Publication:
        if status == "SCHEDULED" and request.run_id == studio.run_id:
            raise ManualRequiredError("예약 저장 전 중단")
        return real_save(
            request,
            status,
            buffer_post_id=buffer_post_id,
            published_at=published_at,
            permalink=permalink,
        )

    monkeypatch.setattr(videos, "save_publication", save_once_unknown)


@needs_db
@pytest.mark.parametrize("status", ["SCHEDULED", "PUBLISHED"])
def test_x01_recovers_lost_booking_without_permitting_cleanup(
    studio: Studio,
    monkeypatch: pytest.MonkeyPatch,
    status: Literal["SCHEDULED", "PUBLISHED"],
) -> None:
    studio.outside.post = PostResult(
        status,
        REEL if status == "PUBLISHED" else None,
        datetime.now(UTC).replace(microsecond=0) if status == "PUBLISHED" else None,
    )
    waiting = studio.made()
    mp4 = _private_video(studio)
    req = waiting.interrupts[0].value
    build = _build_with_cleanup(studio, cleanup_enabled=False)

    _lose_booking_after_done(studio, monkeypatch)
    reply = studio.world.reply(req, "approve") | {
        "reviewer_id": studio.run_id,
        "publish_at": _soon(),
    }
    after = answer(studio.run_id, reply, build, Silent())

    assert run_status(after) == "MANUAL_REQUIRED"
    assert after.values["buffer_post_id"] == f"post-{studio.run_id}"
    assert after.values["cleanup_verified"] is False
    assert after.values["publication"] == ("PENDING" if status == "SCHEDULED" else "UNKNOWN")
    assert mp4.exists()


@needs_db
def test_x01_to_c01_cleanup_disabled_holds_and_keeps_mp4(studio: Studio) -> None:
    build, mp4 = _reject_before_creation(studio, cleanup_enabled=False)

    with open_run(studio.run_id) as saver:
        snap = build(saver).get_state({"configurable": {"thread_id": studio.run_id}})
    assert run_status(snap) == "MANUAL_REQUIRED"
    assert snap.values["cleanup_verified"] is False
    assert mp4.exists()
    assert not any(e.node.startswith(_CLEANUP_PREFIX) for e in run_records.read(studio.run_id))


@needs_db
def test_x01_to_c01_cleanup_enabled_deletes_verified_mp4(studio: Studio) -> None:
    build, mp4 = _reject_before_creation(studio, cleanup_enabled=True)

    with open_run(studio.run_id) as saver:
        snap = build(saver).get_state({"configurable": {"thread_id": studio.run_id}})
    assert run_status(snap) == "COMPENSATED"
    assert snap.values["cleanup_verified"] is True
    assert not mp4.exists()
    node = _cleanup_event_node(studio, snap.values["approval_digest"], mp4)
    events = [e for e in run_records.read(studio.run_id) if e.node == node]
    assert [e.status for e in events] == ["STARTED", "SUCCEEDED"]


@needs_db
def test_c01_rejects_writable_dir_or_busy_storage_lock_and_routes_to_confirm(
    studio: Studio,
) -> None:
    build, mp4 = _reject_before_creation(studio, cleanup_enabled=True)
    assert not mp4.exists()

    # 새 파일로 재검증: C01 실행 직전 권한이 넓어지면 CONFIRM으로 보낸다.
    mp4.write_bytes(studio.run_id.encode())
    mp4.chmod(0o600)
    run_dir = mp4.parent
    run_dir.chmod(0o777)
    try:
        with open_run(studio.run_id) as saver:
            graph = build(saver)
            config: RunnableConfig = {"configurable": {"thread_id": studio.run_id}}
            snap = graph.get_state(config)
            assert snap.values["cleanup_verified"] is True
            # C01만 다시 돌리기 위해 체크포인트를 X01 직후로 되돌린다.
            graph.update_state(
                config,
                {"publication": "FAILED", "cleanup_verified": True},
                as_node="X01",
            )
            after = runs._run(graph, config, None, Silent())
        assert run_status(after) == "MANUAL_REQUIRED"
        assert after.interrupts[0].value["stage"] == "CONFIRM"
        assert after.interrupts[0].value["node"] == "C01"
        assert mp4.exists()
    finally:
        run_dir.chmod(0o700)

    # 2) 저장소 권고 잠금이 이미 잡혀 있으면 not_done 재진입 시에도 CONFIRM으로 보낸다.
    req_id = after.interrupts[0].value["request_id"]
    target_video = videos.videos(studio.run_id)[-1]
    from reelforge.cleanup import VideoTarget

    target = VideoTarget(
        studio.run_id,
        target_video.video_id,
        target_video.version,
        target_video.sha256,
        "SERVER",
        str(mp4),
    )
    with open_locked(f"video_storage:{_target_key(target)}", "busy"):
        reentered = answer(
            studio.run_id,
            {
                "request_id": req_id,
                "decision": "not_done",
                "feedback": "재확인 요청",
                "reviewer_id": studio.run_id,
                "role": "ADMIN",
            },
            build,
            Silent(),
        )
    assert run_status(reentered) == "MANUAL_REQUIRED"
    assert reentered.interrupts[0].value["stage"] == "CONFIRM"
    assert reentered.interrupts[0].value["node"] == "C01"
    assert mp4.exists()


@needs_db
def test_c01_confirm_done_checks_file_and_retention_and_reconciles_event(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, mp4 = _reject_before_creation(studio, cleanup_enabled=True)
    # C01이 이전 실행에서 UNKNOWN을 남긴 상황을 만든다.
    mp4.write_bytes(studio.run_id.encode())
    mp4.chmod(0o600)
    with open_run(studio.run_id) as saver:
        graph = build(saver)
        config: RunnableConfig = {"configurable": {"thread_id": studio.run_id}}
        snap = graph.get_state(config)
        approval = snap.values["approval_digest"]
        node = _cleanup_event_node(studio, approval, mp4)
        run_records.finished(studio.run_id, node, "UNKNOWN", error="CLEANUP_RESULT_UNVERIFIED")
        graph.update_state(
            config,
            {"publication": "FAILED", "cleanup_verified": True},
            as_node="X01",
        )
        waiting = runs._run(graph, config, None, Silent())
    req = waiting.interrupts[0].value
    assert req["stage"] == "CONFIRM" and req["node"] == "C01"

    client = _admin_client(studio, monkeypatch, build, cleanup_enabled=True)
    payload = {"request_id": req["request_id"], "decision": "done", "feedback": "수동 삭제 확인"}

    # 파일이 아직 남아 있으면 409
    assert client.post(f"/admin/confirmations/{studio.run_id}", json=payload).status_code == 409

    # 파일을 지워도 미확인 RETENTION 의도가 있으면 409
    mp4.unlink()
    retention_node = f"RETENTION:DELETE_SERVER:v1:{'a' * 64}"
    with connect() as conn:
        conn.execute(
            "insert into execution_events (run_id, node, status) values (%s, %s, 'UNKNOWN')",
            (studio.run_id, retention_node),
        )
    assert client.post(f"/admin/confirmations/{studio.run_id}", json=payload).status_code == 409

    # RETENTION 의도가 해결된 뒤에만 200(COMPENSATED)과 SUCCEEDED 정합 기록이 남는다.
    run_records.finished(studio.run_id, retention_node, "FAILED")
    done = client.post(f"/admin/confirmations/{studio.run_id}", json=payload)
    assert done.status_code == 200
    assert done.json() == {"run_id": studio.run_id, "run_status": "COMPENSATED", "request": None}
    events = [e for e in run_records.read(studio.run_id) if e.node == node]
    assert events[-1].status == "SUCCEEDED"


@needs_db
def test_recovery_get_and_verify_publication_scheduled_and_published(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    studio.outside.post = PostResult("UNKNOWN", None)
    waiting = studio.made()
    _private_video(studio)
    req = waiting.interrupts[0].value
    build = _build_with_cleanup(studio, cleanup_enabled=False)

    real_save = videos.save_publication
    with monkeypatch.context() as patch:
        _lose_booking_after_done(studio, patch)
        reply = studio.world.reply(req, "approve") | {
            "reviewer_id": studio.run_id,
            "publish_at": (now + timedelta(hours=2)).isoformat(),
        }
        answer(studio.run_id, reply, build, Silent())
    assert videos.save_publication is real_save
    booked_before = len(studio.outside.booked)
    assert booked_before == 1

    user_client = _admin_client(studio, monkeypatch, build, role="USER")
    assert user_client.get(f"/admin/recovery/{studio.run_id}").status_code == 403
    assert (
        user_client.post(
            f"/admin/recovery/{studio.run_id}/verify-publication",
            json={"feedback": "확인"},
        ).status_code
        == 403
    )

    admin = _admin_client(studio, monkeypatch, build, role="ADMIN")
    assert admin.get("/admin/recovery/missing-run-id").status_code == 404

    # 읽기 전용 GET은 로컬 경로를 노출하지 않고 post=UNKNOWN 상태를 보여준다.
    plan = admin.get(f"/admin/recovery/{studio.run_id}")
    assert plan.status_code == 200
    body = plan.json()
    assert body["run_id"] == studio.run_id
    assert body["action"] == "MANUAL"
    assert body["post"] == {"status": "UNKNOWN", "published_at": None, "url": None}
    assert str(studio.folder) not in plan.text

    # Buffer 결과가 UNKNOWN 또는 FAILED면 409로 거절한다.
    for bad_status in cast(list[Literal["UNKNOWN", "FAILED"]], ["UNKNOWN", "FAILED"]):
        studio.outside.post = PostResult(bad_status, None)
        res = admin.post(
            f"/admin/recovery/{studio.run_id}/verify-publication",
            json={"feedback": "Buffer 확인"},
        )
        assert res.status_code == 409
    assert len(studio.outside.booked) == booked_before

    # SCHEDULED로 확인되면 B01을 다시 부르지 않고 V01 -> LATER(SCHEDULED)로 이어진다.
    studio.outside.post = PostResult("SCHEDULED", None)
    scheduled = admin.post(
        f"/admin/recovery/{studio.run_id}/verify-publication",
        json={"feedback": "Buffer 예약 목록에서 확인"},
    )
    assert scheduled.status_code == 200
    assert scheduled.json() == {
        "run_id": studio.run_id,
        "run_status": "SCHEDULED",
        "publication": "PENDING",
        "buffer_post_id": f"post-{studio.run_id}",
    }
    assert len(studio.outside.booked) == booked_before
    saved_entry = videos.publication(studio.run_id)
    assert saved_entry is not None and saved_entry.buffer_post_id == f"post-{studio.run_id}"
    assert any(
        e.node == "RECOVERY:VERIFY_POST" and e.status == "SUCCEEDED"
        for e in run_records.read(studio.run_id)
    )


@needs_db
def test_verify_publication_resumes_published_post_to_f01(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    published_at = datetime.now(UTC).replace(microsecond=0)
    studio.outside.post = PostResult("PUBLISHED", REEL, published_at)
    waiting = studio.made()
    _private_video(studio)
    req = waiting.interrupts[0].value
    build = _build_with_cleanup(studio, cleanup_enabled=False)

    with monkeypatch.context() as patch:
        _lose_booking_after_done(studio, patch)
        reply = studio.world.reply(req, "approve") | {
            "reviewer_id": studio.run_id,
            "publish_at": _soon(),
        }
        answer(studio.run_id, reply, build, Silent())
    booked_before = len(studio.outside.booked)

    admin = _admin_client(studio, monkeypatch, build, role="ADMIN")
    res = admin.post(
        f"/admin/recovery/{studio.run_id}/verify-publication",
        json={"feedback": "실제 게시 확인"},
    )
    assert res.status_code == 200
    assert res.json() == {
        "run_id": studio.run_id,
        "run_status": "PUBLISHED",
        "publication": "PUBLISHED",
        "buffer_post_id": f"post-{studio.run_id}",
    }
    assert len(studio.outside.booked) == booked_before
    # feedback 원문은 execution_events에 남기지 않는다.
    events = run_records.read(studio.run_id)
    assert any(e.node == "RECOVERY:VERIFY_POST" and e.status == "SUCCEEDED" for e in events)
    assert all("실제 게시 확인" not in repr(e) for e in events)


@needs_db
def test_verify_restart_resumes_only_v01_and_records_admin(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reelforge.publication_schedule import PublicationCheckRunner, _list_candidates, unresolved

    waiting = studio.made()
    _private_video(studio)
    req = waiting.interrupts[0].value
    build = _build_with_cleanup(studio)
    with monkeypatch.context() as patch:
        _lose_booking_after_done(studio, patch)
        reply = studio.world.reply(req, "approve") | {
            "reviewer_id": studio.run_id,
            "publish_at": _soon(),
        }
        answer(studio.run_id, reply, build, Silent())
    booked = len(studio.outside.booked)
    studio.outside.post = PostResult("SCHEDULED", None)
    admin = _admin_client(studio, monkeypatch, build)
    with monkeypatch.context() as patch:

        def crash(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("server stopped before V01")

        patch.setattr(runs, "_run", crash)
        patch.setattr(runs, "_stopped", lambda *args: None)
        response = admin.post(
            f"/admin/recovery/{studio.run_id}/verify-publication",
            json={"feedback": "비공개 확인 내용"},
        )
        assert response.status_code == 500
    with connect() as conn:
        row = conn.execute(
            "select v.actor, v.approval_digest, v.booking_key, v.post_id, e.created_at"
            " from recovery_verifications v join execution_events e using (event_log_id)"
            " where e.run_id = %s",
            (studio.run_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == studio.run_id and row[1] and row[2].startswith("buffer:")
    assert row[3] == f"post-{studio.run_id}" and row[4] is not None
    assert "비공개 확인 내용" not in repr(row)
    assert studio.run_id in _list_candidates()
    runner = PublicationCheckRunner(build, Silent(), list_candidates=lambda: [studio.run_id])
    with monkeypatch.context() as patch:
        patch.setattr(run_records, "pending_verification", lambda run_id: ("wrong", row[2], row[3]))

        def no_lookup(post_id: str) -> PostResult:
            pytest.fail("불일치한 근거로 Buffer를 조회했습니다")

        patch.setattr(studio.outside, "result", no_lookup)
        guarded = _build_with_cleanup(studio)
        blocked = PublicationCheckRunner(guarded, Silent(), list_candidates=lambda: [studio.run_id])
        assert blocked().outcomes[0].status == "SKIPPED"
        found = next(item for item in unresolved(guarded) if item["run_id"] == studio.run_id)
        assert (found["action"], found["reason"]) == ("MANUAL", "VERIFICATION_MISMATCH")
    assert len(studio.outside.booked) == booked
    result = runner()
    assert result.checked_count == 1
    assert result.outcomes[0].run_status == "SCHEDULED"
    assert len(studio.outside.booked) == booked
    assert (
        sum(e.node == "V01" and e.status == "STARTED" for e in run_records.read(studio.run_id)) == 1
    )
