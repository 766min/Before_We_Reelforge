"""V01 예약 게시 확인 러너·스케줄러·관리자 API 테스트."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.types import StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]
from test_runs import QUIET, first, on_db, reply, reviewable  # type: ignore[import-not-found]

from adapters import migrate, run_records, users
from adapters.checkpoint import open_run
from common.exceptions import FatalError, RetryableError
from reelforge import server
from reelforge.auth import COOKIE
from reelforge.graph import Update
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
        list_scheduled=lambda: ["future", "working", "failing", "due"],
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

    # non-SCHEDULED 상태(FAILED / CONFIRM / H00)는 list_scheduled가 잘못 넘겨도 절대 재개하지 않는다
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
        list_scheduled=lambda: [working_id, other_id],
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
        list_scheduled=lambda: [run_id],
        proceed_run=race_proceed,
    )
    summary = runner()
    assert summary.skipped_count == 1
    assert v01_calls == 2
    rec = run_records.get_run(run_id)
    assert rec is not None and rec.status == "PUBLISHED"
