"""V01 예약 게시 확인 러너·스케줄러·관리자 API 테스트."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.types import StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]
from test_publication_nodes import (  # type: ignore[import-not-found]
    DUE,
    HASH,
    PAGE,
    SENT,
    download,
    selected_result,
)
from test_publication_nodes import Publisher as FakeBuffer
from test_publication_nodes import run_id as ledger_run  # noqa: F401
from test_runs import (  # type: ignore[import-not-found]
    QUIET,
    Recorder,
    first,
    on_db,
    reply,
    reviewable,
    when_free,
)

from adapters import migrate, run_records, run_views, users, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.publisher import PostResult
from reelforge import publication_schedule, server
from reelforge.auth import COOKIE
from reelforge.graph import Update
from reelforge.publication_nodes import BookingNode, PublicationResultNode
from reelforge.publication_schedule import (
    PublicationCheckRunner,
    PublicationCheckSchedule,
    _parse_due,
    publication_schedule_router,
)
from reelforge.runs import Build, answer, proceed, start


def _fake_snapshot(
    run_id: str,
    *,
    stage: str | None = "V01",
    next_check_at: object = None,
) -> StateSnapshot:
    interrupts = (
        (SimpleNamespace(value={"stage": stage, "next_check_at": next_check_at}),)
        if stage is not None
        else ()
    )
    return StateSnapshot(
        values={"run_id": run_id},
        next=("V01",) if stage == "V01" else (),
        config={"configurable": {"thread_id": run_id}},
        metadata=None,
        created_at=None,
        parent_config=None,
        tasks=(),
        interrupts=interrupts,  # type: ignore[arg-type]
    )


def test_parse_due_requires_aware_iso_string() -> None:
    assert _parse_due("2026-12-29T01:00:00Z") == datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
    assert _parse_due("2026-12-29T10:00:00+09:00") == datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
    for bad in ("2026-12-29T01:00:00", "2026-12-29", "later", "", None, 123):
        assert _parse_due(bad) is None


def test_runner_unit_skips_not_due_working_and_isolates_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    snapshots = {
        "future": _fake_snapshot("future", next_check_at=(now + timedelta(minutes=5)).isoformat()),
        "working": _fake_snapshot(
            "working", next_check_at=(now - timedelta(minutes=1)).isoformat()
        ),
        "failing": _fake_snapshot(
            "failing", next_check_at=(now - timedelta(minutes=1)).isoformat()
        ),
        "due": _fake_snapshot("due", next_check_at=(now - timedelta(minutes=1)).isoformat()),
    }
    proceed_calls: list[str] = []

    class FakeGraph:
        def get_state(self, config: Any) -> StateSnapshot:
            return snapshots[config["configurable"]["thread_id"]]

    @contextmanager
    def fake_open_read() -> Iterator[Any]:
        yield None

    def fake_proceed(
        run_id: str,
        build: Build,
        notifier: Any,
        *,
        check: Any = None,
    ) -> StateSnapshot:
        proceed_calls.append(run_id)
        if run_id == "failing":
            err = RetryableError("비밀Buffer토큰이포함된오류")
            raise err
        return StateSnapshot(
            values={"run_id": run_id, "publication": "PUBLISHED"},
            next=(),
            config={"configurable": {"thread_id": run_id}},
            metadata=None,
            created_at=None,
            parent_config=None,
            tasks=(),
            interrupts=(),
        )

    runner = PublicationCheckRunner(
        build=lambda saver: FakeGraph(),  # type: ignore[arg-type, return-value]
        notifier=QUIET,
        now=lambda: now,
        list_candidates=lambda: ["future", "working", "failing", "due"],
        is_working=lambda rid: rid == "working",
        open_read=fake_open_read,
        proceed_run=fake_proceed,
    )

    with caplog.at_level(logging.ERROR):
        summary = runner()

    assert proceed_calls == ["failing", "due"]
    assert (summary.checked_count, summary.skipped_count, summary.failed_count) == (1, 2, 1)
    by_id = {item.run_id: item for item in summary.outcomes}
    assert by_id["future"].status == "SKIPPED"
    assert by_id["working"].status == "SKIPPED"
    assert by_id["failing"].status == "FAILED"
    assert by_id["failing"].error_type == "RetryableError"
    assert by_id["due"].status == "CHECKED"
    assert by_id["due"].run_status == "PUBLISHED"
    assert "RetryableError" in caplog.text
    assert "비밀Buffer토큰" not in caplog.text


def test_schedule_validation_lifecycle_and_error_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for bad in (0, -5, 3601, True, 1.5):
        with pytest.raises(FatalError):
            PublicationCheckSchedule(lambda: None, interval_seconds=bad)  # type: ignore[arg-type]

    ran = Event()

    err = ValueError("비밀예외문구")

    def failing() -> None:
        ran.set()
        raise err

    schedule = PublicationCheckSchedule(failing, interval_seconds=60)
    assert schedule.status() == {"running": False, "interval_seconds": 60, "next_run_at": None}
    schedule.start()
    try:
        started = schedule.status()
        assert started["running"] is True
        assert started["interval_seconds"] == 60
        assert started["next_run_at"] is not None
        with caplog.at_level(logging.ERROR):
            schedule._fire()
        assert ran.is_set()
        assert "ValueError" in caplog.text
        assert "비밀예외문구" not in caplog.text
    finally:
        schedule.stop()
    assert schedule.status()["running"] is False


def test_unresolved_rechecks_admin_after_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = users.User("a-1", "a@example.org", "ADMIN", None, "관리자")
    user = users.User("a-1", "a@example.org", "USER", None, "관리자")
    now = {"admin-token": admin}
    monkeypatch.setattr(users, "find", now.get)

    def read(build: Build) -> list[dict[str, Any]]:
        now["admin-token"] = user
        return [{"run_id": "secret-run"}]

    monkeypatch.setattr(publication_schedule, "unresolved", read)
    app = server.create_app(
        extra_routers=(publication_schedule_router(on_db(Run()), QUIET, runner=lambda: None),)
    )
    path = "/admin/publications/unresolved"
    assert TestClient(app, base_url=server.ORIGIN).get(path).status_code == 401
    client = TestClient(app, base_url=server.ORIGIN, cookies={COOKIE: "admin-token"})
    response = client.get(path)
    assert response.status_code == 403
    assert "secret-run" not in response.text


def test_publication_schedule_router_auth_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = {
        "user-token": users.User("u-1", "u@example.org", "USER", None, "팀원"),
        "admin-token": users.User("a-1", "a@example.org", "ADMIN", None, "관리자"),
    }
    monkeypatch.setattr(users, "find", accounts.get)
    app = server.create_app(
        extra_routers=(
            publication_schedule_router(
                on_db(Run()),
                QUIET,
                interval_seconds=15,
                runner=lambda: None,
            ),
        )
    )
    with TestClient(app, base_url=server.ORIGIN) as client:
        assert client.get("/admin/publications/schedule").status_code == 401
        assert (
            client.get(
                "/admin/publications/schedule",
                headers={"Cookie": f"{COOKIE}=user-token"},
            ).status_code
            == 403
        )
        ok = client.get(
            "/admin/publications/schedule",
            headers={"Cookie": f"{COOKIE}=admin-token"},
        )
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        body = ok.json()
        assert body["running"] is True
        assert body["interval_seconds"] == 15
        assert body["next_run_at"] is not None


@pytest.fixture
def pg_run_ids(made_runs: list[str]) -> Iterator[tuple[str, str, str]]:
    migrate.run()
    base = "bef37v_" + os.urandom(4).hex()
    r2 = base + "_two"
    r3 = base + "_three"
    made_runs.extend([base, r2, r3])
    with reviewable(base):
        yield base, r2, r3
    for rid in (base, r2, r3):
        with open_run(rid) as saver:
            saver.delete_thread(rid)


def _schedule_run(run_id: str, run: Run) -> None:
    build = on_db(run)
    waiting = start(first(run_id), build, QUIET)
    answer(run_id, reply(waiting, decision="approve"), build, QUIET)


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_pg_runner_checks_due_v01_and_skips_future_and_working(
    pg_run_ids: tuple[str, str, str],
) -> None:
    run_id, working_id, other_id = pg_run_ids
    t0 = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
    v01_calls = 0

    def scripted_v01(s: Any) -> Update:
        nonlocal v01_calls
        v01_calls += 1
        if v01_calls == 1:
            return {
                "publication": "PENDING",
                "next_check_at": (t0 + timedelta(minutes=10)).isoformat(),
            }
        if v01_calls == 2:
            return {
                "publication": "PENDING",
                "next_check_at": (t0 + timedelta(minutes=30)).isoformat(),
            }
        return {"publication": "PUBLISHED", "permalink": "https://example.com/ok"}

    run = Run(V01=scripted_v01)
    build = on_db(run)
    _schedule_run(run_id, run)
    assert v01_calls == 1

    # 아직 t0 + 10m 전이면 V01을 부르지 않는다
    early = PublicationCheckRunner(build, QUIET, now=lambda: t0 + timedelta(minutes=5))()
    outcome_early = next(item for item in early.outcomes if item.run_id == run_id)
    assert outcome_early.status == "SKIPPED"
    assert v01_calls == 1

    # t0 + 10m 경과 -> PENDING + 새 next_check_at(t0+30m)으로 SCHEDULED 유지
    due1 = PublicationCheckRunner(build, QUIET, now=lambda: t0 + timedelta(minutes=10))()
    outcome1 = next(item for item in due1.outcomes if item.run_id == run_id)
    assert outcome1.status == "CHECKED"
    assert outcome1.run_status == "SCHEDULED"
    assert outcome1.next_check_at == (t0 + timedelta(minutes=30)).isoformat()
    assert v01_calls == 2

    # 실행 중(advisory lock 보유)이면 건너뛴다
    with open_run(run_id):
        locked = PublicationCheckRunner(build, QUIET, now=lambda: t0 + timedelta(minutes=30))()
        assert next(item for item in locked.outcomes if item.run_id == run_id).status == "SKIPPED"
        assert v01_calls == 2

    # t0 + 30m 경과 -> PUBLISHED -> F01 실행 후 PUBLISHED 종료
    due2 = PublicationCheckRunner(build, QUIET, now=lambda: t0 + timedelta(minutes=30))()
    outcome2 = next(item for item in due2.outcomes if item.run_id == run_id)
    assert outcome2.status == "CHECKED"
    assert outcome2.run_status == "PUBLISHED"
    assert outcome2.next_check_at is None
    assert v01_calls == 3
    assert "F01" in run.calls

    # V01이 아닌 실행(M01 실패, H00)은 list_candidates가 넘겨도 재개하지 않는다
    def fail_m01(s: Any) -> Update:
        raise FatalError("치명 오류")

    failed_run = Run(M01=fail_m01)
    with pytest.raises(FatalError):
        start(first(working_id), on_db(failed_run), QUIET)
    failed_run.calls.clear()

    h00_run = Run(
        check_adoption=lambda s: {
            "result": "ASK",
            "evaluation_id": "e1",
            "sha256": "a" * 64,
            "basis_sha256": "0" * 64,
            "basis": None,
            "reason": "확인 필요",
        }
    )
    start(first(other_id), on_db(h00_run), QUIET)
    h00_run.calls.clear()

    mixed = PublicationCheckRunner(
        on_db(Run()),
        QUIET,
        now=lambda: t0 + timedelta(hours=1),
        list_candidates=lambda: [working_id, other_id],
    )()
    assert mixed.skipped_count == 2
    assert failed_run.calls == []
    assert h00_run.calls == []


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_pg_runner_locked_check_skips_when_checked_concurrently(
    pg_run_ids: tuple[str, str, str],
) -> None:
    run_id, _, _ = pg_run_ids
    t0 = datetime(2026, 12, 29, 2, 0, tzinfo=UTC)
    v01_calls = 0

    def v01(s: Any) -> Update:
        nonlocal v01_calls
        v01_calls += 1
        if v01_calls == 1:
            return {"publication": "PENDING", "next_check_at": t0.isoformat()}
        return {"publication": "PUBLISHED", "permalink": "https://example.com/done"}

    run = Run(V01=v01)
    build = on_db(run)
    _schedule_run(run_id, run)
    assert v01_calls == 1

    # 사전 조회는 통과했지만 proceed 진입 직전 다른 워커가 이미 PUBLISHED로 끝낸 상황
    def race_proceed(
        run_id: str,
        build: Build,
        notifier: Any,
        *,
        check: Any = None,
    ) -> StateSnapshot:
        proceed(run_id, build, notifier)
        return proceed(run_id, build, notifier, check=check)

    runner = PublicationCheckRunner(
        build,
        QUIET,
        now=lambda: t0,
        list_candidates=lambda: [run_id],
        proceed_run=race_proceed,
    )
    summary = runner()
    assert summary.skipped_count == 1
    assert v01_calls == 2
    rec = run_records.get_run(run_id)
    assert rec is not None and rec.status == "PUBLISHED"


def _booked_build(run_id: str, buffer: Any) -> Build:
    """B01과 V01은 실제 노드이고 Buffer만 가짜인 그래프."""

    def save_video(s: Any) -> Update:
        drive_id = f"drive-{run_id}"
        videos.stored(s["video_id"], s["video_version"], drive_id)
        return {"drive_file_id": drive_id}

    chosen = f"{run_id}@1"
    results = {
        chosen: selected_result(run_id),
        "b@1": {**selected_result("b"), "score": 59},
        "c@1": {**selected_result("c"), "score": 58},
    }
    return on_db(  # type: ignore[no-any-return]
        Run(
            P04=lambda s: {"phase": "GENERAL", "expected": list(results)},
            E01=lambda s: {"results": results},
            M03=lambda s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": "preview",
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            S01=save_video,
            S02=lambda s: {"notion_id": PAGE},
            B01=BookingNode(buffer, download, lambda s: True),
            V01=PublicationResultNode(buffer),
        )
    )


def _approve(run_id: str, build: Build, notifier: Any = QUIET) -> StateSnapshot:
    waiting = start(first(run_id), build, notifier)
    return answer(run_id, reply(waiting, decision="approve", reviewer_id=run_id), build, notifier)


def _die_at(run_id: str, stop: str, recheck: bool) -> None:
    """stop의 시작을 기록한 직후 프로세스를 끈다. recheck면 저장된 실행을 이어 가다가 끈다."""
    build = _booked_build(run_id, FakeBuffer())
    real = run_records.started

    def started(run_id: str, node: str, status: str) -> None:
        real(run_id, node, status)
        if node == stop:
            os._exit(9)

    run_records.started = started
    if recheck:
        proceed(run_id, build, QUIET)
    else:
        _approve(run_id, build)


def _killed_at(run_id: str, node: str, *, recheck: bool = False) -> None:
    child = get_context("spawn").Process(target=_die_at, args=(run_id, node, recheck))
    child.start()
    child.join(30)
    assert child.exitcode == 9

    def unlocked() -> None:
        with open_run(run_id):
            pass

    when_free(unlocked)
    assert _status(run_id) == "PUBLISHING"


def _status(run_id: str) -> str | None:
    record = run_records.get_run(run_id)
    return record.status if record else None


def _bookings(run_id: str) -> tuple[Any, Any]:
    """게시 원장과 외부 작업 기록에 남은 게시물 ID."""
    with connect() as conn:
        return tuple(  # type: ignore[return-value]
            conn.execute(f"select {column} from {table} where run_id = %s", (run_id,)).fetchall()
            for table, column in (
                ("publications", "buffer_post_id"),
                ("external_resources", "external_id"),
            )
        )


ONE_BOOKING = ([("post",)], [("post",)])


@pytest.fixture
def booked_run(ledger_run: str) -> Iterator[str]:  # noqa: F811
    yield ledger_run
    with open_run(ledger_run) as saver:
        saver.delete_thread(ledger_run)
    with connect() as conn:
        conn.execute("delete from execution_events where run_id = %s", (ledger_run,))


def _unresolved(run_id: str, build: Build, monkeypatch: pytest.MonkeyPatch) -> Any:
    """새로 켠 앱의 관리자 API가 이 실행을 어떻게 보여 주는지. 없으면 None."""
    admin = users.User("a-1", "a@example.org", "ADMIN", None, "관리자")
    monkeypatch.setattr(users, "find", {"admin-token": admin}.get)
    app = server.create_app(
        extra_routers=(publication_schedule_router(build, QUIET, runner=lambda: None),)
    )
    client = TestClient(app, base_url=server.ORIGIN, cookies={COOKIE: "admin-token"})
    response = client.get("/admin/publications/unresolved")
    assert response.status_code == 200
    assert "비밀" not in response.text
    return next((row for row in response.json() if row["run_id"] == run_id), None)


def _outcome(runner: PublicationCheckRunner, run_id: str) -> Any:
    return next(item for item in runner().outcomes if item.run_id == run_id)


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
@pytest.mark.parametrize(
    ("node", "recheck", "lookups"),
    [("V01", False, ["post"]), ("V01", True, ["post"]), ("LATER", False, [])],
)
def test_pg_run_killed_while_checking_is_checked_again_without_booking(
    booked_run: str, node: str, recheck: bool, lookups: list[str]
) -> None:
    if recheck:
        _approve(booked_run, _booked_build(booked_run, FakeBuffer()))
    _killed_at(booked_run, node, recheck=recheck)
    assert _bookings(booked_run) == ONE_BOOKING
    buffer = FakeBuffer()
    build = _booked_build(booked_run, buffer)

    found = _outcome(PublicationCheckRunner(build, QUIET), booked_run)
    assert (found.status, found.run_status, found.next_check_at) == ("CHECKED", "SCHEDULED", DUE)
    assert buffer.lookups == lookups
    assert _status(booked_run) == "SCHEDULED"

    # 예약 시각이 되면 평소처럼 게시를 확인한다
    buffer.post = PostResult("PUBLISHED", None, SENT)
    later = PublicationCheckRunner(build, QUIET, now=lambda: SENT)
    assert _outcome(later, booked_run).run_status == "PUBLISHED"
    assert buffer.schedule_calls == 0
    assert _bookings(booked_run) == ONE_BOOKING


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_pg_temporary_lookup_error_is_retried_next_round(
    booked_run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = FakeBuffer()
    build = _booked_build(booked_run, buffer)
    ok = buffer.result

    def unavailable(post_id: str) -> PostResult:
        ok(post_id)
        raise RetryableError("비밀Buffer문구")

    buffer.result = unavailable
    with pytest.raises(RetryableError):
        _approve(booked_run, build)
    assert _status(booked_run) == "FAILED"

    runner = PublicationCheckRunner(build, QUIET)
    assert _outcome(runner, booked_run).status == "FAILED"
    assert _unresolved(booked_run, build, monkeypatch) == {
        "run_id": booked_run,
        "action": "RETRY",
        "stage": "V01",
        "publication": "PENDING",
        "buffer_post_id": "post",
        "recorded_post_id": "post",
    }

    buffer.result = ok
    assert _outcome(runner, booked_run).status == "CHECKED"
    assert _unresolved(booked_run, build, monkeypatch) is None
    assert _status(booked_run) == "SCHEDULED"
    assert buffer.lookups == ["post"] * 3
    assert buffer.schedule_calls == 1
    assert _bookings(booked_run) == ONE_BOOKING


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_pg_run_changing_status_while_listing_is_handled_once(
    booked_run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUBLISHING을 읽은 직후 FAILED로 바뀌어 두 조회에 모두 나와도 한 번만 다룬다."""
    _killed_at(booked_run, "V01")
    build = _booked_build(booked_run, FakeBuffer())
    real = run_views.with_status

    def changing(status: str) -> list[str]:
        found: list[str] = real(status)
        if status == "PUBLISHING":
            run_records.set_status(booked_run, "FAILED")
        return found

    monkeypatch.setattr(run_views, "with_status", changing)
    rows = publication_schedule.unresolved(build)
    assert [row["action"] for row in rows if row["run_id"] == booked_run] == ["RETRY"]

    run_records.set_status(booked_run, "PUBLISHING")
    outcomes = PublicationCheckRunner(build, QUIET)().outcomes
    assert [item.status for item in outcomes if item.run_id == booked_run] == ["CHECKED"]


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_pg_mismatched_booking_stays_visible_without_buffer_calls(
    booked_run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """게시물 ID가 원장과 다르면 조회하지 않고 사람에게 넘기고, 다시 켜도 계속 보여 준다."""
    _killed_at(booked_run, "V01")
    with connect() as conn:
        conn.execute(
            "update publications set buffer_post_id = 'other' where run_id = %s", (booked_run,)
        )
    buffer, notifier = FakeBuffer(), Recorder()
    build = _booked_build(booked_run, buffer)
    runner = PublicationCheckRunner(build, notifier)

    found = _outcome(runner, booked_run)
    assert (found.status, found.run_status) == ("CHECKED", "MANUAL_REQUIRED")
    assert _status(booked_run) == "MANUAL_REQUIRED"
    assert len(notifier.sent) == 1
    for _ in range(2):  # 다음 회차가 지나도, 앱을 새로 만들어도 남는다
        assert booked_run not in {item.run_id for item in runner().outcomes}
        assert _unresolved(booked_run, build, monkeypatch) == {
            "run_id": booked_run,
            "action": "MANUAL",
            "stage": None,
            "publication": "UNKNOWN",
            "buffer_post_id": "post",
            "recorded_post_id": "other",
        }
    assert len(notifier.sent) == 1
    assert (buffer.lookups, buffer.schedule_calls) == ([], 0)


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
@pytest.mark.parametrize("node", ["X01", "F01", "M02"])
def test_pg_unresolved_separates_x01_from_confirm_and_production(
    pg_run_ids: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch, node: str
) -> None:
    """X01에서 멈춘 실행만 보여 준다. CONFIRM 대기는 확인 API가, 제작 실패는 다른 화면이 맡는다."""
    run_id, _, _ = pg_run_ids

    def manual(s: Any) -> Update:
        raise ManualRequiredError("비밀문구")

    nodes: dict[str, Any] = {node: manual}
    if node == "X01":
        nodes["V01"] = lambda s: {"publication": "UNKNOWN"}
    build = on_db(Run(**nodes))
    if node == "F01":
        _schedule_run(run_id, Run(**nodes))
    else:
        with pytest.raises(ManualRequiredError):
            _schedule_run(run_id, Run(**nodes))
    assert _status(run_id) == "MANUAL_REQUIRED"
    found = _unresolved(run_id, build, monkeypatch)
    assert (found and (found["action"], found["stage"])) == (
        ("MANUAL", "X01") if node == "X01" else None
    )


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
@pytest.mark.parametrize("node", ["B01", "X01", "V01"])
def test_pg_run_that_cannot_continue_is_shown_as_manual(
    booked_run: str, monkeypatch: pytest.MonkeyPatch, node: str
) -> None:
    """예약됐는지 모르거나 다시 돌려도 소용없는 실행은 건드리지 않고 드러낸다."""
    buffer = FakeBuffer()
    build = _booked_build(booked_run, buffer)
    if node == "V01":
        buffer.result = lambda post_id: (_ for _ in ()).throw(FatalError("비밀Buffer문구"))
        with pytest.raises(FatalError):
            _approve(booked_run, build)
    elif node == "B01":
        _killed_at(booked_run, "B01")
    else:
        _killed_at(booked_run, "V01")
        with connect() as conn:
            conn.execute(
                "update publications set buffer_post_id = 'other' where run_id = %s", (booked_run,)
            )
        _killed_at(booked_run, "X01", recheck=True)
    calls, status = buffer.schedule_calls, _status(booked_run)
    events = run_records.read(booked_run)

    assert _outcome(PublicationCheckRunner(build, QUIET), booked_run).status == "SKIPPED"
    found = _unresolved(booked_run, build, monkeypatch)
    assert (found["action"], found["stage"]) == ("MANUAL", node)
    with open_run(booked_run):  # 다른 곳에서 진행 중이면 멈춘 것이 아니다
        assert _unresolved(booked_run, build, monkeypatch) is None
    assert buffer.schedule_calls == calls
    assert (_status(booked_run), run_records.read(booked_run)) == (status, events)


def test_next_step_manual_on_cancelled_and_check_on_v01_retryable() -> None:
    from typing import cast

    from langgraph.types import PregelTask

    from reelforge.graph import run_status
    from reelforge.publication_schedule import _next_step

    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    cancelled_terminal = StateSnapshot(
        values={"run_id": "r1", "approval_digest": "d1", "publication": "CANCELLED"},
        next=(),
        config={"configurable": {"thread_id": "r1"}},
        metadata=None,
        created_at=None,
        parent_config=None,
        tasks=(),
        interrupts=(),
    )
    assert run_status(cancelled_terminal) == "MANUAL_REQUIRED"
    assert _next_step(cancelled_terminal, now) == "MANUAL"

    v01_retryable = StateSnapshot(
        values={"run_id": "r2", "publication": "PENDING"},
        next=("V01",),
        config={"configurable": {"thread_id": "r2"}},
        metadata=None,
        created_at=None,
        parent_config=None,
        tasks=(PregelTask("v01-task", "V01", (), error=cast(Any, "RetryableError('timeout')")),),
        interrupts=(),
    )
    assert _next_step(v01_retryable, now) == "CHECK"
