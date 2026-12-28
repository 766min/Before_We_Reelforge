"""예약 실행 배치 러너의 중복 방지 키, 격리 동작, 스케줄 연동을 확인한다."""

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Interrupt, StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import migrate, run_records, settings
from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.notifier import Notifier
from reelforge import schedule
from reelforge.graph import run_status
from reelforge.intake_node import make_dedup_key
from reelforge.runs import Build, Graph
from reelforge.schedule import ScanSchedule, schedule_router
from reelforge.state import Input, State
from reelforge.til_runner import (
    BatchSummary,
    RunOutcome,
    StartRun,
    TilBatchRunner,
    TopicBatch,
    batch_dedup_key,
    is_run_recorded,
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
