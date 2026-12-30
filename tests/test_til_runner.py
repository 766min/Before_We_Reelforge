"""예약 실행 배치 러너의 중복 방지 키, 격리 동작, 스케줄 연동을 확인한다."""

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Interrupt, StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_runs import reply, reviewable  # type: ignore[import-not-found]

from adapters import migrate, run_records, settings
from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.notifier import Notifier
from reelforge import recovery, runs, schedule
from reelforge.graph import RunStatus, run_status
from reelforge.intake_node import make_dedup_key
from reelforge.runs import Build, Graph
from reelforge.schedule import ScanSchedule, schedule_router
from reelforge.state import Input, State
from reelforge.til_runner import (
    BatchSummary,
    ExistingRun,
    ProceedRun,
    RunOutcome,
    StartRun,
    TilBatchRunner,
    TopicBatch,
    batch_dedup_key,
    is_run_recorded,
    lookup_recorded_run,
    resume_recorded_run,
)


class _Quiet:
    def send(self, text: str) -> None:
        pass


QUIET = _Quiet()


def _snapshot(
    values: dict[str, Any],
    next_nodes: tuple[str, ...] = ("H02",),
    *,
    stage: str | None = "H02",
) -> StateSnapshot:
    config: RunnableConfig = {"configurable": {"thread_id": values["run_id"]}}
    interrupts = (Interrupt(value={"stage": stage}),) if stage else ()
    return StateSnapshot(values, next_nodes, config, None, None, None, (), interrupts)


def _unused_build(saver: BaseCheckpointSaver[Any]) -> Graph:
    raise AssertionError("unit test should not compile a graph")


def _in_memory_start(saver: InMemorySaver) -> StartRun:
    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        graph = build(saver)
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        graph.invoke(cast(State, first), config)
        return graph.get_state(config)

    return start


@pytest.fixture
def schedule_db(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    rows: dict[str, str] = {}

    def write(key: str, value: str, updated_by: str) -> None:
        rows.update({key: value, "updated_by": updated_by})

    def advance(key: str, value: str, updated_by: str, *, given: tuple[str, str, str]) -> bool:
        other, expected, default = given
        new = rows.get(key, "") < value and rows.get(other, default) == expected
        if new:
            rows[key] = value
        return new

    monkeypatch.setattr(settings, "read", rows.get)
    monkeypatch.setattr(settings, "write", write)
    monkeypatch.setattr(settings, "advance", advance)
    monkeypatch.delenv("SCAN_CRON", raising=False)
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-26T00:00:00+09:00")
    return rows


def test_batch_dedup_key_is_order_insensitive_and_canonical() -> None:
    first = batch_dedup_key("topic-a", ("upload/S02@r1", "upload/S01@r1"), "cfg-1")
    second = batch_dedup_key("topic-a", ["upload/S01@r1", "upload/S02@r1"], "cfg-1")
    expected = hashlib.sha256(
        json.dumps(
            {
                "config_rev": "cfg-1",
                "source_refs": ["upload/S01@r1", "upload/S02@r1"],
                "topic_id": "topic-a",
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    assert first == second == expected
    assert re.fullmatch(r"[0-9a-f]{64}", first)


def test_batch_dedup_key_changes_with_topic_and_config_rev() -> None:
    base = batch_dedup_key("topic-a", ("upload/S01@r1",), "cfg-1")
    assert base != batch_dedup_key("topic-b", ("upload/S01@r1",), "cfg-1")
    assert base != batch_dedup_key("topic-a", ("upload/S01@r1",), "cfg-2")


@pytest.mark.parametrize(
    ("topic_id", "refs", "config_rev", "exc"),
    [
        ("", ("upload/S01@r1",), "cfg-1", FatalError),
        ("Bad-Topic", ("upload/S01@r1",), "cfg-1", FatalError),
        ("topic_1", ("upload/S01@r1",), "cfg-1", FatalError),
        ("topic-", ("upload/S01@r1",), "cfg-1", FatalError),
        ("topic-a", (), "cfg-1", FatalError),
        ("topic-a", ("bad",), "cfg-1", FatalError),
        ("topic-a", ("upload/S1@r1",), "cfg-1", FatalError),
        ("topic-a", ("upload/S01@r0",), "cfg-1", FatalError),
        ("topic-a", ("up load/S01@r1",), "cfg-1", FatalError),
        ("topic-a", ("upload/S01@r1",), "", FatalError),
        ("topic-a", ("upload/S01@r1",), "   ", FatalError),
        ("topic-a", ("upload/S01@r1",), "cfg 1", FatalError),
        ("topic-a", ("upload/S01@r1", "upload/S01@r1"), "cfg-1", ManualRequiredError),
        ("topic-a", ("upload/S01@r1", "notion/S02@r1"), "cfg-1", ManualRequiredError),
        ("topic-a", ("upload/S01@r1", "upload/S01@r1", "bad"), "cfg-1", FatalError),
    ],
)
def test_batch_dedup_key_rejects_invalid_inputs(
    topic_id: str, refs: Sequence[str], config_rev: str, exc: type[Exception]
) -> None:
    with pytest.raises(exc):
        batch_dedup_key(topic_id, refs, config_rev)


@pytest.mark.parametrize("config_rev", ["", "   ", "cfg 1", "cfg-1\n"])
def test_runner_rejects_invalid_config_rev(config_rev: str) -> None:
    with pytest.raises(FatalError):
        TilBatchRunner(
            discover=lambda: (),
            build=_unused_build,
            notifier=QUIET,
            config_rev=config_rev,
        )


def test_empty_discovery_starts_nothing() -> None:
    calls: list[Input] = []

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        calls.append(first)
        return _snapshot(dict(first))

    runner = TilBatchRunner(
        discover=lambda: (),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        start_run=start,
    )
    summary = runner()
    assert summary == BatchSummary(config_rev="cfg-1", outcomes=())
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (0, 0, 0)
    assert calls == []


def test_starts_multiple_batches_in_order_with_their_own_run_ids() -> None:
    started: list[Input] = []
    batches = (
        TopicBatch("topic-a", ("upload/S01@r1",)),
        TopicBatch("topic-b", ("notion/S02@r1", "notion/S03@r2")),
    )

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        assert build is _unused_build
        assert notifier is QUIET
        if len(started) == 1:
            return _snapshot(dict(first), next_nodes=("H02",), stage="H02")
        return _snapshot(dict(first), next_nodes=("A01",), stage=None)

    runner = TilBatchRunner(
        discover=lambda: batches,
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        start_run=start,
    )
    summary = runner()
    assert len(started) == 2
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (2, 0, 0)
    assert [row["topic_id"] for row in started] == ["topic-a", "topic-b"]
    assert [row["source_refs"] for row in started] == [
        ["upload/S01@r1"],
        ["notion/S02@r1", "notion/S03@r2"],
    ]
    assert all(row["config_rev"] == "cfg-1" for row in started)
    assert all(re.fullmatch(r"[a-z0-9_-]+", row["run_id"]) for row in started)
    assert started[0]["run_id"] != started[1]["run_id"]
    assert [o.run_status for o in summary.outcomes] == ["PENDING_APPROVAL", "DRAFT"]
    assert [o.status for o in summary.outcomes] == ["STARTED", "STARTED"]


def test_in_batch_duplicate_is_skipped_regardless_of_ref_order() -> None:
    started: list[Input] = []
    id_calls: list[tuple[TopicBatch, str]] = []
    batches = (
        TopicBatch("topic-a", ("upload/S02@r1", "upload/S01@r1")),
        TopicBatch("topic-a", ("upload/S01@r1", "upload/S02@r1")),
    )

    def new_id(batch: TopicBatch, dedup_key: str) -> str:
        id_calls.append((batch, dedup_key))
        return f"run-{len(id_calls)}"

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        return _snapshot(dict(first))

    runner = TilBatchRunner(
        discover=lambda: batches,
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        new_run_id=new_id,
        start_run=start,
    )
    summary = runner()
    expected_key = batch_dedup_key("topic-a", ("upload/S01@r1", "upload/S02@r1"), "cfg-1")
    assert len(started) == 1
    assert len(id_calls) == 1
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (1, 1, 0)
    assert summary.outcomes[0] == RunOutcome(
        topic_id="topic-a",
        run_id="run-1",
        dedup_key=expected_key,
        status="STARTED",
        run_status="PENDING_APPROVAL",
    )
    assert summary.outcomes[1] == RunOutcome(
        topic_id="topic-a",
        run_id="",
        dedup_key=expected_key,
        status="SKIPPED",
    )


def test_externally_started_batch_is_skipped_without_creating_run_id() -> None:
    started: list[Input] = []
    id_calls: list[str] = []
    batch = TopicBatch("topic-a", ("upload/S01@r1",))
    expected_key = batch_dedup_key("topic-a", ("upload/S01@r1",), "cfg-1")

    def new_id(batch: TopicBatch, dedup_key: str) -> str:
        id_calls.append(dedup_key)
        return "run-1"

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        return _snapshot(dict(first))

    runner = TilBatchRunner(
        discover=lambda: (batch,),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        is_already_started=lambda key: key == expected_key,
        new_run_id=new_id,
        start_run=start,
    )
    summary = runner()
    assert started == []
    assert id_calls == []
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (0, 1, 0)
    assert summary.outcomes == (
        RunOutcome(
            topic_id="topic-a",
            run_id="",
            dedup_key=expected_key,
            status="SKIPPED",
        ),
    )


def test_dedup_key_is_the_one_a01_recomputes() -> None:
    refs = ("upload/S02@r1", "upload/S01@r1")
    assert batch_dedup_key("topic-a", refs, "cfg-1") == make_dedup_key("topic-a", refs, "cfg-1")


def test_explicit_dedup_key_must_match_the_inputs() -> None:
    started: list[Input] = []
    key = batch_dedup_key("topic-a", ("upload/S01@r1",), "cfg-1")
    batches = (
        TopicBatch("topic-a", ("upload/S01@r1",), dedup_key=key),
        TopicBatch("topic-b", ("upload/S02@r1",), dedup_key="custom-key-1"),
        TopicBatch("topic-c", ("upload/S03@r1",), dedup_key=key),
        TopicBatch("topic-d", ("upload/S04@r1",), dedup_key=""),
        TopicBatch("topic-e", ("upload/S05@r1", "notion/S06@r1"), dedup_key=key),
        TopicBatch("topic-f", (), dedup_key=key),
    )

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        return _snapshot(dict(first))

    summary = TilBatchRunner(
        discover=lambda: batches,
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        start_run=start,
    )()
    assert [row["dedup_key"] for row in started] == [key]
    assert [(o.status, o.error_type) for o in summary.outcomes] == [
        ("STARTED", None),
        ("FAILED", "FatalError"),
        ("FAILED", "FatalError"),
        ("FAILED", "FatalError"),
        ("FAILED", "ManualRequiredError"),
        ("FAILED", "FatalError"),
    ]
    assert all(o.run_id == "" and o.dedup_key == "" for o in summary.outcomes[1:])


@pytest.mark.parametrize("broken", ["key", "lookup", "run_id", "status"])
def test_failure_at_each_point_does_not_stop_the_next_batch(
    broken: str, caplog: pytest.LogCaptureFixture
) -> None:
    started: list[str] = []
    refs = ("upload/S01@r1",)
    # 짝이 없는 서로게이트는 형식 검사를 지나 키를 만들 때 UnicodeEncodeError를 낸다
    bad = TopicBatch("topic-bad", ("\ud800/S01@r1",) if broken == "key" else refs)
    bad_key = "" if broken == "key" else batch_dedup_key("topic-bad", refs, "cfg-1")

    def lookup(key: str) -> bool:
        if broken == "lookup" and key == bad_key:
            raise RetryableError("SECRET-SENTINEL")
        return False

    def new_id(batch: TopicBatch, key: str) -> str:
        if broken == "run_id" and key == bad_key:
            raise RuntimeError("SECRET-SENTINEL")
        return "run-" + batch.topic_id

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first["topic_id"])
        unknown = broken == "status" and first["topic_id"] == "topic-bad"
        return _snapshot(dict(first), stage="SECRET-SENTINEL" if unknown else "H02")

    with caplog.at_level(logging.WARNING):
        failed, ok = TilBatchRunner(
            discover=lambda: (bad, TopicBatch("topic-ok", refs)),
            build=_unused_build,
            notifier=QUIET,
            config_rev="cfg-1",
            is_already_started=lookup,
            new_run_id=new_id,
            start_run=start,
        )().outcomes

    assert (ok.status, ok.run_status) == ("STARTED", "PENDING_APPROVAL")
    if broken == "status":  # 이미 시작했으므로 실행 ID를 남겨 확인할 수 있게 한다
        assert started == ["topic-bad", "topic-ok"]
        assert (failed.status, failed.run_id) == ("STARTED", "run-topic-bad")
        assert (failed.run_status, failed.error_type) == (None, "KeyError")
    else:
        kinds = {"key": "UnicodeEncodeError", "lookup": "RetryableError", "run_id": "RuntimeError"}
        assert started == ["topic-ok"]
        assert (failed.status, failed.run_id) == ("FAILED", "")
        assert (failed.dedup_key, failed.error_type) == (bad_key, kinds[broken])
    assert "topic-bad" in caplog.text
    assert "SECRET-SENTINEL" not in caplog.text


def test_invalid_generated_run_id_is_isolated_and_next_batch_runs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    started: list[Input] = []
    batches = (
        TopicBatch("topic-bad-id", ("upload/S01@r1",)),
        TopicBatch("topic-good-id", ("upload/S02@r1",)),
    )
    ids = iter(["RUN-1", "run_2"])
    bad_key = batch_dedup_key("topic-bad-id", ("upload/S01@r1",), "cfg-1")

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        return _snapshot(dict(first))

    with caplog.at_level(logging.WARNING):
        runner = TilBatchRunner(
            discover=lambda: batches,
            build=_unused_build,
            notifier=QUIET,
            config_rev="cfg-1",
            new_run_id=lambda b, k: next(ids),
            start_run=start,
        )
        summary = runner()

    assert [row["topic_id"] for row in started] == ["topic-good-id"]
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (1, 0, 1)
    assert summary.outcomes[0] == RunOutcome(
        topic_id="topic-bad-id",
        run_id="",
        dedup_key=bad_key,
        status="FAILED",
        error_type="FatalError",
    )
    assert summary.outcomes[1].status == "STARTED"
    assert "topic-bad-id" in caplog.text
    assert "FatalError" in caplog.text


def test_per_batch_errors_are_isolated_and_hide_exception_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secrets = {
        "topic-manual": "SECRET-SENTINEL-MANUAL",
        "topic-retry": "SECRET-SENTINEL-RETRY",
        "topic-fatal": "SECRET-SENTINEL-FATAL",
        "topic-runtime": "SECRET-SENTINEL-RUNTIME",
    }
    errors: dict[str, Exception] = {
        "topic-manual": ManualRequiredError(secrets["topic-manual"]),
        "topic-retry": RetryableError(secrets["topic-retry"]),
        "topic-fatal": FatalError(secrets["topic-fatal"]),
        "topic-runtime": RuntimeError(secrets["topic-runtime"]),
    }
    batches = (
        TopicBatch("topic-manual", ("upload/S01@r1",)),
        TopicBatch("topic-retry", ("upload/S02@r1",)),
        TopicBatch("topic-fatal", ("upload/S03@r1",)),
        TopicBatch("topic-runtime", ("upload/S04@r1",)),
        TopicBatch("Invalid_Topic", ("upload/S05@r1",)),
        TopicBatch("topic-bad-ref", ("bad-ref",)),
        TopicBatch("topic-ok", ("upload/S06@r1",)),
    )
    started: list[str] = []

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        topic_id = first["topic_id"]
        if topic_id in errors:
            raise errors[topic_id]
        started.append(topic_id)
        return _snapshot(dict(first))

    with caplog.at_level(logging.WARNING):
        runner = TilBatchRunner(
            discover=lambda: batches,
            build=_unused_build,
            notifier=QUIET,
            config_rev="cfg-1",
            new_run_id=lambda b, k: f"run-{len(k[:6])}-{b.topic_id.lower().replace('_', '-')}",
            start_run=start,
        )
        summary = runner()

    assert started == ["topic-ok"]
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (1, 0, 6)
    assert [(o.topic_id, o.status, o.error_type) for o in summary.outcomes] == [
        ("topic-manual", "FAILED", "ManualRequiredError"),
        ("topic-retry", "FAILED", "RetryableError"),
        ("topic-fatal", "FAILED", "FatalError"),
        ("topic-runtime", "FAILED", "RuntimeError"),
        ("Invalid_Topic", "FAILED", "FatalError"),
        ("topic-bad-ref", "FAILED", "FatalError"),
        ("topic-ok", "STARTED", None),
    ]
    for secret in secrets.values():
        assert secret not in caplog.text
        assert all(secret not in repr(outcome) for outcome in summary.outcomes)
    for expected in (
        "ManualRequiredError",
        "RetryableError",
        "FatalError",
        "RuntimeError",
        "topic-bad-ref",
    ):
        assert expected in caplog.text
    assert "Invalid_Topic" not in caplog.text  # 형식이 틀린 주제 ID에는 비공개 내용이 섞일 수 있다


def test_discover_exception_propagates() -> None:
    def broken() -> Sequence[TopicBatch]:
        raise RetryableError("discovery failed")

    runner = TilBatchRunner(
        discover=broken,
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
    )
    with pytest.raises(RetryableError, match="discovery failed"):
        runner()


def test_schedule_fire_runs_real_graph_once_per_slot(schedule_db: dict[str, str]) -> None:
    saver = InMemorySaver()
    run = Run((80, 59, 58))
    discover_calls = 0

    def discover() -> Sequence[TopicBatch]:
        nonlocal discover_calls
        discover_calls += 1
        return (TopicBatch("til-topic", ("upload/S01@r1",)),)

    def build(checkpointer: BaseCheckpointSaver[Any]) -> Graph:
        return cast(Graph, run.app.builder.compile(checkpointer=checkpointer))

    runner = TilBatchRunner(
        discover=discover,
        build=build,
        notifier=QUIET,
        config_rev="cfg-2026-12",
        new_run_id=lambda b, k: "run-scheduled-1",
        start_run=_in_memory_start(saver),
    )
    scan = ScanSchedule(runner)
    scan.sync()
    scan._fire("0 0 * * *")

    assert schedule_db["scan_last_run"] == "2026-12-26T00:00:00+09:00"
    assert discover_calls == 1
    calls_after_first = list(run.calls)
    assert calls_after_first[0] == "A01"
    assert "M03" in calls_after_first

    config: RunnableConfig = {"configurable": {"thread_id": "run-scheduled-1"}}
    saved = build(saver).get_state(config)
    assert run_status(saved) == "PENDING_APPROVAL"
    assert saved.values["topic_id"] == "til-topic"
    assert saved.values["source_refs"] == ["upload/S01@r1"]
    assert saved.values["config_rev"] == "cfg-2026-12"
    assert saved.values["dedup_key"] == batch_dedup_key(
        "til-topic", ("upload/S01@r1",), "cfg-2026-12"
    )

    # 같은 슬롯으로 다시 _fire가 호출되어도 러너는 재실행되지 않는다
    scan._fire("0 0 * * *")
    assert discover_calls == 1
    assert run.calls == calls_after_first


def test_schedule_router_accepts_til_batch_runner(schedule_db: dict[str, str]) -> None:
    saver = InMemorySaver()
    run = Run((80, 59, 58))
    runner = TilBatchRunner(
        discover=lambda: (TopicBatch("til-router", ("upload/S01@r1",)),),
        build=lambda checkpointer: run.app.builder.compile(checkpointer=checkpointer),
        notifier=QUIET,
        config_rev="cfg-router",
        start_run=_in_memory_start(saver),
    )
    app = FastAPI()
    app.include_router(schedule_router(runner, admin=lambda: "admin-1"))
    with TestClient(app) as client:
        response = client.get("/admin/schedule")
        assert response.status_code == 200
        assert response.json()["applied"] == "0 0 * * *"
        updated = client.put("/admin/schedule", json={"scan_cron": "0 6 * * *"})
        assert updated.status_code == 200
        assert updated.json()["applied"] == "0 6 * * *"
        assert schedule_db["scan_cron"] == "0 6 * * *"


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_same_batch_makes_one_run_across_rounds_and_at_the_same_time(made_runs: list[str]) -> None:
    migrate.run()
    config_rev = "cfg-" + os.urandom(4).hex()
    refs = ("upload/S01@r1", "upload/S02@r1")
    run_id = batch_dedup_key("topic-a", refs, config_rev)[:32]
    made_runs.append(run_id)
    during: list[RunOutcome] = []

    def scan(order: tuple[str, ...]) -> RunOutcome:
        return TilBatchRunner(
            discover=lambda: (TopicBatch("topic-a", order),),
            build=lambda saver: run.app.builder.compile(checkpointer=saver),
            notifier=QUIET,
            config_rev=config_rev,
        )().outcomes[0]

    def meanwhile(s: State) -> dict[str, str]:
        if threading.current_thread() is threading.main_thread():
            with ThreadPoolExecutor(1) as other:  # 첫 실행이 도는 중에 다른 진입점이 시작한다
                during.append(other.submit(scan, refs).result(30))
        return {"intake": "NEW"}

    run = Run((80, 59, 58), A01=meanwhile)
    try:
        first = scan(refs)
        calls = list(run.calls)
        again = scan(refs[::-1])  # 다음 회차에 순서만 바뀌어 다시 발견됐다
    finally:
        with open_run(run_id) as saver:
            saver.delete_thread(run_id)
    assert (first.run_id, first.run_status) == (run_id, "PENDING_APPROVAL")
    assert [(o.status, o.run_id, o.error_type) for o in during] == [
        ("FAILED", run_id, "RetryableError")
    ]
    assert again == first
    assert run.calls == calls


@pytest.mark.parametrize(
    "key",
    ["", "   ", "\n", "INVALID-KEY", "abc def" + "0" * 30, "UPPER" + "0" * 30],
)
def test_is_run_recorded_skips_db_for_blank_or_invalid_key(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    def fail(run_id: str) -> bool:
        raise AssertionError("DB should not be called for an invalid dedup_key")

    monkeypatch.setattr(run_records, "exists", fail)
    assert is_run_recorded(key) is False


def test_is_run_recorded_checks_first_32_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    answers = iter([True, False])

    def fake_exists(run_id: str) -> bool:
        seen.append(run_id)
        return next(answers)

    key = "a1" * 32
    monkeypatch.setattr(run_records, "exists", fake_exists)
    assert is_run_recorded(key) is True
    assert is_run_recorded(key) is False
    assert seen == [key[:32], key[:32]]


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_recorded_batch_is_skipped_on_next_db_run(made_runs: list[str]) -> None:
    migrate.run()
    config_rev = "cfg-rec-" + os.urandom(4).hex()
    refs = ("upload/S01@r1", "upload/S02@r1")
    run_id = batch_dedup_key("topic-a", refs, config_rev)[:32]
    made_runs.append(run_id)
    run = Run((80, 59, 58))

    def scan(order: tuple[str, ...]) -> RunOutcome:
        return TilBatchRunner(
            discover=lambda: (TopicBatch("topic-a", order),),
            build=lambda saver: run.app.builder.compile(checkpointer=saver),
            notifier=QUIET,
            config_rev=config_rev,
            is_already_started=is_run_recorded,
        )().outcomes[0]

    try:
        first = scan(refs)
        calls = list(run.calls)
        second = scan(refs[::-1])
    finally:
        with open_run(run_id) as saver:
            saver.delete_thread(run_id)

    assert (first.status, first.run_id, first.run_status) == ("STARTED", run_id, "PENDING_APPROVAL")
    assert run_records.exists(run_id) is True
    assert second == RunOutcome("topic-a", "", first.dedup_key, "SKIPPED")
    assert run.calls == calls


def _record(run_id: str, status: str) -> run_records.RunRecord:
    now = datetime.now(UTC)
    return run_records.RunRecord(run_id, run_id, status, now, now)


@pytest.mark.parametrize(
    "run_id",
    ["", "   ", "\n", "INVALID-ID", "abc def", "UPPER_1"],
)
def test_lookup_recorded_run_skips_db_for_blank_or_invalid_id(
    monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("DB should not be called for an invalid run_id")

    monkeypatch.setattr(run_records, "get_run", fail)
    monkeypatch.setattr(recovery, "inspect_saved_run", fail)
    assert lookup_recorded_run(run_id, _unused_build) is None


@pytest.mark.parametrize("lookup", [False, True])
def test_batch_without_a_run_id_is_skipped_and_the_rest_still_starts(lookup: bool) -> None:
    started: list[str] = []

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first["topic_id"])
        return StateSnapshot(dict(first), (), {}, None, None, None, (), ())

    extra: dict[str, Any] = {"find_existing": lambda run_id, build: None} if lookup else {}
    summary = TilBatchRunner(
        discover=lambda: (
            TopicBatch("topic-old", ("upload/S01@r1",)),
            TopicBatch("topic-now", ("upload/S02@r1",)),
        ),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        new_run_id=lambda batch, key: None if batch.topic_id == "topic-old" else key[:32],
        start_run=start,
        **extra,
    )()
    assert [(o.status, o.run_id, o.run_status) for o in summary.outcomes][0] == (
        "SKIPPED",
        "",
        None,
    )
    assert started == ["topic-now"]


def test_lookup_recorded_run_returns_none_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_inspect(run_id: str, build: Build) -> recovery.RecoveryPlan:
        raise AssertionError("checkpoint should only be read for FAILED runs")

    monkeypatch.setattr(run_records, "get_run", lambda run_id: None)
    monkeypatch.setattr(recovery, "inspect_saved_run", fail_inspect)
    assert lookup_recorded_run("run-missing", _unused_build) is None


@pytest.mark.parametrize(
    "status",
    [
        "DRAFT",
        "RENDERING",
        "PENDING_SELECT",
        "PENDING_APPROVAL",
        "SCHEDULED",
        "PUBLISHING",
        "PUBLISHED",
        "HELD",
        "DISCARDED",
        "COMPENSATED",
        "MANUAL_REQUIRED",
    ],
)
def test_lookup_recorded_run_marks_non_failed_statuses_not_recoverable(
    monkeypatch: pytest.MonkeyPatch, status: RunStatus
) -> None:
    def fail_inspect(run_id: str, build: Build) -> recovery.RecoveryPlan:
        raise AssertionError("checkpoint should only be read for FAILED runs")

    monkeypatch.setattr(run_records, "get_run", lambda run_id: _record(run_id, status))
    monkeypatch.setattr(recovery, "inspect_saved_run", fail_inspect)
    assert lookup_recorded_run("run-1", _unused_build) == ExistingRun(
        "run-1", status, recoverable=False
    )


@pytest.mark.parametrize("action", ["RESUME", "MANUAL", "VERIFY_POST", "ANSWER", "COMPLETE"])
def test_lookup_recorded_run_follows_the_recovery_plan(
    monkeypatch: pytest.MonkeyPatch, action: recovery.Action
) -> None:
    def inspect(run_id: str, build: Build) -> recovery.RecoveryPlan:
        assert (run_id, build) == ("run-1", _unused_build)
        return recovery.RecoveryPlan(action, "P01", "")

    monkeypatch.setattr(run_records, "get_run", lambda run_id: _record(run_id, "FAILED"))
    monkeypatch.setattr(recovery, "inspect_saved_run", inspect)
    assert lookup_recorded_run("run-1", _unused_build) == ExistingRun(
        "run-1", "FAILED", recoverable=action == "RESUME"
    )


@pytest.mark.parametrize("status", ["DRAFT", "PENDING_APPROVAL", "PUBLISHED", "MANUAL_REQUIRED"])
def test_existing_non_recoverable_run_is_skipped_with_id_and_status(status: RunStatus) -> None:
    started: list[Input] = []
    proceeded: list[str] = []
    batch = TopicBatch("topic-a", ("upload/S01@r1",))
    key = batch_dedup_key("topic-a", ("upload/S01@r1",), "cfg-1")
    existing_id = key[:32]

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        return _snapshot(dict(first))

    def proceed(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
        proceeded.append(run_id)
        return _snapshot({"run_id": run_id})

    summary = TilBatchRunner(
        discover=lambda: (batch, TopicBatch("topic-a", ("upload/S01@r1",))),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        find_existing=lambda run_id, build: ExistingRun(existing_id, status, recoverable=False),
        start_run=start,
        proceed_run=proceed,
    )()

    assert started == []
    assert proceeded == []
    assert (
        summary.started_count,
        summary.resumed_count,
        summary.skipped_count,
        summary.failed_count,
    ) == (0, 0, 2, 0)
    assert summary.outcomes == (
        RunOutcome(
            topic_id="topic-a",
            run_id=existing_id,
            dedup_key=key,
            status="SKIPPED",
            run_status=status,
            needs_recovery=False,
        ),
        RunOutcome("topic-a", "", key, "SKIPPED"),
    )


def test_recoverable_run_reports_needs_recovery_or_resumes() -> None:
    batch = TopicBatch("topic-retry", ("upload/S01@r1",))
    key = batch_dedup_key("topic-retry", ("upload/S01@r1",), "cfg-1")
    existing_id = key[:32]
    started: list[Input] = []
    proceeded: list[str] = []

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first)
        return _snapshot(dict(first))

    def proceed(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
        assert build is _unused_build
        assert notifier is QUIET
        proceeded.append(run_id)
        return _snapshot(
            {"run_id": run_id, "source_refs": list(batch.source_refs)},
            next_nodes=("H02",),
            stage="H02",
        )

    waiting_summary = TilBatchRunner(
        discover=lambda: (batch,),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        find_existing=lambda run_id, build: ExistingRun(existing_id, "FAILED", recoverable=True),
        start_run=start,
    )()
    assert waiting_summary.outcomes == (
        RunOutcome(
            topic_id="topic-retry",
            run_id=existing_id,
            dedup_key=key,
            status="SKIPPED",
            run_status="FAILED",
            needs_recovery=True,
        ),
    )
    assert (waiting_summary.resumed_count, waiting_summary.skipped_count) == (0, 1)

    resumed_summary = TilBatchRunner(
        discover=lambda: (batch,),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        find_existing=lambda run_id, build: ExistingRun(existing_id, "FAILED", recoverable=True),
        start_run=start,
        proceed_run=proceed,
    )()
    assert started == []
    assert proceeded == [existing_id]
    assert (
        resumed_summary.started_count,
        resumed_summary.resumed_count,
        resumed_summary.skipped_count,
        resumed_summary.failed_count,
    ) == (0, 1, 0, 0)
    assert resumed_summary.outcomes == (
        RunOutcome(
            topic_id="topic-retry",
            run_id=existing_id,
            dedup_key=key,
            status="RESUMED",
            run_status="PENDING_APPROVAL",
            needs_recovery=False,
        ),
    )


@pytest.mark.parametrize(
    ("saved_sources", "split_refs"),
    [
        (["upload/S01@r1", "upload/S02@r1"], [123]),
        (["upload/S01@r1", "upload/S02@r1"], ["upload/S02@r1", None]),
        (["upload/S01@r1", "upload/S02@r1"], [""]),
        (["upload/S01@r1", "upload/S02@r1"], ["upload/S99@r1"]),
        (["upload/S01@r1", "upload/S02@r1"], ["upload/S01@r1", "upload/S02@r1"]),
        (["upload/S01@r1", "upload/S02@r1"], "upload/S02@r1"),
        (["upload/S01@r1"], []),
    ],
)
def test_invalid_split_source_refs_in_started_snapshot_fails_closed(
    saved_sources: list[str], split_refs: Any
) -> None:
    batch = TopicBatch("topic-split", ("upload/S01@r1", "upload/S02@r1"))
    key = batch_dedup_key(batch.topic_id, batch.source_refs, "cfg-1")

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        return _snapshot(
            {
                **first,
                "source_refs": saved_sources,
                "split_source_refs": split_refs,
            }
        )

    summary = TilBatchRunner(
        discover=lambda: (batch,),
        build=_unused_build,
        notifier=QUIET,
        config_rev="cfg-1",
        start_run=start,
    )()
    assert summary.outcomes == (
        RunOutcome(
            topic_id="topic-split",
            run_id=key[:32],
            dedup_key=key,
            status="STARTED",
            run_status=None,
            error_type="ManualRequiredError",
        ),
    )


def test_proceed_failure_is_isolated_and_hides_secrets(caplog: pytest.LogCaptureFixture) -> None:
    retry_batch = TopicBatch("topic-retry", ("upload/S01@r1",))
    manual_batch = TopicBatch("topic-manual", ("upload/S02@r1",))
    status_batch = TopicBatch("topic-status", ("upload/S03@r1",))
    ok_batch = TopicBatch("topic-ok", ("upload/S04@r1",))
    retry_id = batch_dedup_key("topic-retry", ("upload/S01@r1",), "cfg-1")[:32]
    manual_id = batch_dedup_key("topic-manual", ("upload/S02@r1",), "cfg-1")[:32]
    status_id = batch_dedup_key("topic-status", ("upload/S03@r1",), "cfg-1")[:32]
    existing = {
        retry_id: ExistingRun(retry_id, "FAILED", recoverable=True),
        manual_id: ExistingRun(manual_id, "FAILED", recoverable=True),
        status_id: ExistingRun(status_id, "FAILED", recoverable=True),
    }
    started: list[str] = []

    def proceed(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
        if run_id == retry_id:
            raise RetryableError("SECRET-RETRY")
        if run_id == manual_id:
            raise ManualRequiredError("SECRET-MANUAL")
        return _snapshot({"run_id": run_id}, stage="SECRET-STAGE")

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        started.append(first["topic_id"])
        return _snapshot(dict(first))

    with caplog.at_level(logging.WARNING):
        summary = TilBatchRunner(
            discover=lambda: (retry_batch, manual_batch, status_batch, ok_batch),
            build=_unused_build,
            notifier=QUIET,
            config_rev="cfg-1",
            find_existing=lambda run_id, build: existing.get(run_id),
            start_run=start,
            proceed_run=proceed,
        )()

    assert started == ["topic-ok"]
    assert [
        (o.topic_id, o.run_id, o.status, o.error_type, o.needs_recovery) for o in summary.outcomes
    ] == [
        ("topic-retry", retry_id, "FAILED", "RetryableError", True),
        ("topic-manual", manual_id, "FAILED", "ManualRequiredError", False),
        ("topic-status", status_id, "RESUMED", "KeyError", False),
        (
            "topic-ok",
            batch_dedup_key("topic-ok", ("upload/S04@r1",), "cfg-1")[:32],
            "STARTED",
            None,
            False,
        ),
    ]
    assert (summary.started_count, summary.resumed_count, summary.failed_count) == (1, 1, 2)
    for secret in ("SECRET-RETRY", "SECRET-MANUAL", "SECRET-STAGE"):
        assert secret not in caplog.text


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_retryable_failure_is_flagged_and_resumed_without_duplicate_effects(
    made_runs: list[str],
) -> None:
    migrate.run()
    config_rev = "cfg-recover-" + os.urandom(4).hex()
    batch_1 = TopicBatch("topic-retry", ("upload/S01@r1", "upload/S02@r1"))
    batch_1_rev = TopicBatch("topic-retry", ("upload/S02@r1", "upload/S01@r1"))
    batch_2 = TopicBatch("topic-ok", ("upload/S03@r1",))
    batch_3 = TopicBatch("topic-new", ("upload/S04@r1",))
    run_id_1 = batch_dedup_key(batch_1.topic_id, batch_1.source_refs, config_rev)[:32]
    run_id_2 = batch_dedup_key(batch_2.topic_id, batch_2.source_refs, config_rev)[:32]
    run_id_3 = batch_dedup_key(batch_3.topic_id, batch_3.source_refs, config_rev)[:32]
    made_runs.extend((run_id_1, run_id_2, run_id_3))

    side_effects: dict[str, int] = {}
    p01_attempts = 0

    def step_1(s: State) -> dict[str, str]:
        topic = s["topic_id"]
        side_effects[topic] = side_effects.get(topic, 0) + 1
        return {"intake": "NEW"}

    def step_2(s: State) -> dict[str, str]:
        nonlocal p01_attempts
        if s["topic_id"] == "topic-retry":
            p01_attempts += 1
            if p01_attempts == 1:
                raise RetryableError("임시 오류")
        return {"normalized_ref": "normalized"}

    def build(saver: BaseCheckpointSaver[Any]) -> Graph:
        return cast(
            Graph,
            Run((80, 59, 58), A01=step_1, P01=step_2).app.builder.compile(checkpointer=saver),
        )

    def scan(
        batches: Sequence[TopicBatch], *, proceed_run: ProceedRun | None = None
    ) -> BatchSummary:
        return TilBatchRunner(
            discover=lambda: batches,
            build=build,
            notifier=QUIET,
            config_rev=config_rev,
            find_existing=lookup_recorded_run,
            proceed_run=proceed_run,
        )()

    try:
        first = scan((batch_1, batch_2))
        recorded_1 = run_records.get_run(run_id_1)
        assert recorded_1 is not None and recorded_1.status == "FAILED"
        assert (
            first.outcomes[0].status,
            first.outcomes[0].run_id,
            first.outcomes[0].error_type,
            first.outcomes[0].needs_recovery,
        ) == ("FAILED", run_id_1, "RetryableError", True)
        assert (
            first.outcomes[1].status,
            first.outcomes[1].run_id,
            first.outcomes[1].run_status,
            first.outcomes[1].needs_recovery,
        ) == ("STARTED", run_id_2, "PENDING_APPROVAL", False)
        assert side_effects == {"topic-retry": 1, "topic-ok": 1}

        waiting = scan((batch_1_rev, batch_2), proceed_run=None)
        assert waiting.outcomes == (
            RunOutcome(
                topic_id="topic-retry",
                run_id=run_id_1,
                dedup_key=first.outcomes[0].dedup_key,
                status="SKIPPED",
                run_status="FAILED",
                needs_recovery=True,
            ),
            RunOutcome(
                topic_id="topic-ok",
                run_id=run_id_2,
                dedup_key=first.outcomes[1].dedup_key,
                status="SKIPPED",
                run_status="PENDING_APPROVAL",
                needs_recovery=False,
            ),
        )
        assert side_effects == {"topic-retry": 1, "topic-ok": 1}

        resumed = scan((batch_1_rev, batch_2, batch_3), proceed_run=resume_recorded_run)
        assert (
            resumed.started_count,
            resumed.resumed_count,
            resumed.skipped_count,
            resumed.failed_count,
        ) == (1, 1, 1, 0)
        assert resumed.outcomes == (
            RunOutcome(
                topic_id="topic-retry",
                run_id=run_id_1,
                dedup_key=first.outcomes[0].dedup_key,
                status="RESUMED",
                run_status="PENDING_APPROVAL",
                needs_recovery=False,
            ),
            RunOutcome(
                topic_id="topic-ok",
                run_id=run_id_2,
                dedup_key=first.outcomes[1].dedup_key,
                status="SKIPPED",
                run_status="PENDING_APPROVAL",
                needs_recovery=False,
            ),
            RunOutcome(
                topic_id="topic-new",
                run_id=run_id_3,
                dedup_key=batch_dedup_key(batch_3.topic_id, batch_3.source_refs, config_rev),
                status="STARTED",
                run_status="PENDING_APPROVAL",
                needs_recovery=False,
            ),
        )
        assert side_effects == {"topic-retry": 1, "topic-ok": 1, "topic-new": 1}
        assert p01_attempts == 2  # topic-retry 실패 1 + 재개 1
    finally:
        for rid in (run_id_1, run_id_2, run_id_3):
            with open_run(rid) as saver:
                saver.delete_thread(rid)


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_non_recoverable_failures_are_not_retried_on_real_db(made_runs: list[str]) -> None:
    migrate.run()
    config_rev = "cfg-noretry-" + os.urandom(4).hex()
    manual_batch = TopicBatch("topic-manual", ("upload/S01@r1",))
    fatal_batch = TopicBatch("topic-fatal", ("upload/S02@r1",))
    manual_id = batch_dedup_key(manual_batch.topic_id, manual_batch.source_refs, config_rev)[:32]
    fatal_id = batch_dedup_key(fatal_batch.topic_id, fatal_batch.source_refs, config_rev)[:32]
    made_runs.extend((manual_id, fatal_id))
    proceed_calls: list[str] = []

    def stop_in_p01(s: State) -> dict[str, str]:
        if s["topic_id"] == "topic-manual":
            raise ManualRequiredError("수동 확인 필요")
        raise FatalError("복구 불가 오류")

    def build(saver: BaseCheckpointSaver[Any]) -> Graph:
        return cast(
            Graph,
            Run((80, 59, 58), P01=stop_in_p01).app.builder.compile(checkpointer=saver),
        )

    def spy_proceed(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
        proceed_calls.append(run_id)
        return resume_recorded_run(run_id, build, notifier)

    try:
        first = TilBatchRunner(
            discover=lambda: (manual_batch, fatal_batch),
            build=build,
            notifier=QUIET,
            config_rev=config_rev,
            find_existing=lookup_recorded_run,
            proceed_run=spy_proceed,
        )()
        assert [(o.status, o.error_type, o.needs_recovery) for o in first.outcomes] == [
            ("FAILED", "ManualRequiredError", False),
            ("FAILED", "FatalError", False),
        ]

        second = TilBatchRunner(
            discover=lambda: (manual_batch, fatal_batch),
            build=build,
            notifier=QUIET,
            config_rev=config_rev,
            find_existing=lookup_recorded_run,
            proceed_run=spy_proceed,
        )()
        assert proceed_calls == []
        assert second.outcomes == (
            RunOutcome(
                topic_id="topic-manual",
                run_id=manual_id,
                dedup_key=first.outcomes[0].dedup_key,
                status="SKIPPED",
                run_status="MANUAL_REQUIRED",
                needs_recovery=False,
            ),
            RunOutcome(
                topic_id="topic-fatal",
                run_id=fatal_id,
                dedup_key=first.outcomes[1].dedup_key,
                status="SKIPPED",
                run_status="FAILED",
                needs_recovery=False,
            ),
        )
    finally:
        for rid in (manual_id, fatal_id):
            with open_run(rid) as saver:
                saver.delete_thread(rid)


UNCERTAIN: dict[str, dict[str, Any]] = {
    "B01": {},
    "V01": {},
    # 예약이 게시되지 않은 것이 확인돼야 정리 단계로 간다
    "C01": {
        "V01": lambda s: {"publication": "FAILED"},
        "X01": lambda s: {"publication": "FAILED", "cleanup_verified": True},
    },
}


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
@pytest.mark.parametrize("raced", [False, True], ids=["before-lookup", "after-lookup"])
@pytest.mark.parametrize("stage", list(UNCERTAIN))
def test_uncertain_external_steps_are_never_resumed_by_a_scan(
    made_runs: list[str], stage: str, raced: bool
) -> None:
    """raced면 P01의 일시 오류로 진단한 직후, 재개하기 전에 다른 곳에서 stage까지 진행한다."""
    migrate.run()
    config_rev = "cfg-uncertain-" + os.urandom(4).hex()
    batch = TopicBatch("topic-stuck", ("upload/S01@r1",))
    other = TopicBatch("topic-next", ("upload/S02@r1",))
    run_id = batch_dedup_key(batch.topic_id, batch.source_refs, config_rev)[:32]
    other_id = batch_dedup_key(other.topic_id, other.source_refs, config_rev)[:32]
    made_runs.extend((run_id, other_id))
    fail_p01 = raced
    proceeded: list[str] = []

    def p01(s: State) -> dict[str, str]:
        nonlocal fail_p01
        if fail_p01:
            fail_p01 = False
            raise RetryableError("임시 오류")
        return {"draft_ref": "draft"}

    def stop(s: State) -> dict[str, str]:
        raise RetryableError("응답을 받지 못함")

    run = Run((80, 59, 58), **{**UNCERTAIN[stage], "P01": p01, stage: stop})

    def build(saver: BaseCheckpointSaver[Any]) -> Graph:
        return cast(Graph, run.app.builder.compile(checkpointer=saver))

    def approve(waiting: StateSnapshot) -> None:
        with pytest.raises(RetryableError):
            runs.answer(run_id, reply(waiting, decision="approve"), build, QUIET)

    def proceed(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
        proceeded.append(run_id)
        if raced:
            approve(runs.proceed(run_id, build, notifier))
        return resume_recorded_run(run_id, build, notifier)

    def saved() -> StateSnapshot:
        with open_run(run_id) as saver:
            return build(saver).get_state({"configurable": {"thread_id": run_id}})

    scan = TilBatchRunner(
        discover=lambda: (batch, other),
        build=build,
        notifier=QUIET,
        config_rev=config_rev,
        find_existing=lookup_recorded_run,
        proceed_run=proceed,
    )
    try:
        first = scan().outcomes[0]
        assert first.status == ("FAILED" if raced else "STARTED")
        with reviewable(run_id):
            # reviewable이 DRAFT로 덮어쓴 상태를 실제로 멈춘 상태로 되돌린다
            run_records.set_status(run_id, "FAILED" if raced else "PENDING_APPROVAL")
            if raced:
                late = scan().outcomes
                assert (late[0].run_id, late[0].status) == (run_id, "FAILED")
                assert late[0].error_type == "ManualRequiredError"
                assert late[1].run_id == other_id  # 막힌 배치가 다음 배치를 막지 않는다
            else:
                approve(saved())
            before, events = saved(), run_records.read(run_id)
            assert run.calls.count(stage) == 1
            for _ in range(2):
                again = scan().outcomes
                assert (again[0].status, again[0].run_id) == ("SKIPPED", run_id)
                assert (again[0].run_status, again[0].needs_recovery) == ("FAILED", False)
                assert (again[1].status, again[1].run_id) == ("SKIPPED", other_id)
            assert proceeded == ([run_id] if raced else [])
            assert run.calls.count(stage) == 1
            assert (saved(), run_records.read(run_id)) == (before, events)
    finally:
        for rid in (run_id, other_id):
            with open_run(rid) as saver:
                saver.delete_thread(rid)
