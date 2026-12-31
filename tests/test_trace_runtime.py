from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any
from uuid import UUID

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from common.exceptions import RetryableError
from ports import tracing
from reelforge import runs, trace_run
from reelforge.state import Input, State


class _Quiet:
    def send(self, message: str) -> None:
        pass


@pytest.fixture
def saver(monkeypatch: pytest.MonkeyPatch) -> InMemorySaver:
    stable = InMemorySaver()

    @contextmanager
    def open_run(run_id: str) -> Iterator[InMemorySaver]:
        yield stable

    monkeypatch.setattr(runs, "open_run", open_run)
    monkeypatch.setattr(runs, "_record", lambda *args: None)
    monkeypatch.setattr(runs, "_stopped", lambda *args: None)
    return stable


def _first(run_id: str) -> Input:
    return {
        "run_id": run_id,
        "dedup_key": run_id,
        "topic_id": "topic",
        "source_refs": ["source"],
        "config_rev": "1",
    }


def _build(
    stage: str,
    seen: list[tuple[str, str, UUID | None]],
    *,
    barrier: Barrier | None = None,
    retry: Callable[[], None] | None = None,
) -> runs.Build:
    class Model:
        def __init__(self, run_id: str) -> None:
            self.run_id = run_id

        def generate(self, prompt: str) -> str:
            seen.append((self.run_id, "unrecorded", None))
            return "ok"

        def generate_traced(self, prompt: str, scope: tracing.TraceScope) -> str:
            assert tracing.current_run_trace_id() == scope.external_trace_id
            seen.append((self.run_id, prompt, scope.external_trace_id))
            return "ok"

    def model(state: State, phase: str) -> dict[str, Any]:
        scope = tracing.TraceScope(step="refine-til", target_id="synthetic-til", version=1)
        tracing.generate_with_trace(Model(state["run_id"]), phase, scope)
        return {}

    def initial(state: State) -> dict[str, Any]:
        if barrier:
            barrier.wait(timeout=5)
        return model(state, "start")

    def after_approval(state: State) -> dict[str, Any]:
        if retry is None:
            interrupt({"stage": stage, "request_id": "waiting"})
        else:
            retry()
        return model(state, "resume")

    graph = StateGraph(State)
    graph.add_node("initial", initial)
    graph.add_node("after_approval", after_approval)
    graph.add_edge(START, "initial")
    graph.add_edge("initial", "after_approval")
    graph.add_edge("after_approval", END)
    return graph.compile


@pytest.mark.usefixtures("saver")
@pytest.mark.parametrize("stage", ["H00", "V01"])
def test_runtime_reuses_trace_across_resume(tmp_path: Path, stage: str) -> None:
    folder = tmp_path / "trace-runs"
    seen: list[tuple[str, str, UUID | None]] = []
    first_build = runs.with_trace_run_store(
        _build(stage, seen), trace_run.TraceRunFileStore(folder)
    )
    first = runs.start(_first("producing"), first_build, _Quiet())
    assert first.interrupts
    assert tracing.current_run_trace_id() is None

    # Construct a fresh production builder and store against the same saved state.
    restarted = runs.with_trace_run_store(_build(stage, seen), trace_run.TraceRunFileStore(folder))
    if stage == "H00":
        last = runs.answer("producing", {"request_id": "waiting"}, restarted, _Quiet())
    else:
        last = runs.proceed("producing", restarted, _Quiet())

    saved = trace_run.TraceRunFileStore(folder).load("producing")
    assert not last.interrupts
    assert saved is not None and saved.version == 4
    assert seen == [("producing", "start", saved), ("producing", "resume", saved)]
    assert saved.hex not in repr(last.values)
    assert saved.hex not in repr(last.config)
    assert tracing.current_run_trace_id() is None


@pytest.mark.usefixtures("saver")
def test_resume_without_mapping_completes_without_recording(tmp_path: Path) -> None:
    seen: list[tuple[str, str, UUID | None]] = []
    initial = _build("H00", seen)
    first = runs.start(_first("older"), initial, _Quiet())
    assert first.interrupts

    store = trace_run.TraceRunFileStore(tmp_path / "trace-runs")
    resumed = runs.with_trace_run_store(_build("H00", seen), store)
    final = runs.answer("older", {"request_id": "waiting"}, resumed, _Quiet())

    assert not final.interrupts
    assert seen == [("older", "start", None), ("older", "unrecorded", None)]
    assert store.load("older") is None
    assert tracing.current_run_trace_id() is None


@pytest.mark.usefixtures("saver")
def test_parallel_production_runs_have_isolated_trace_ids(tmp_path: Path) -> None:
    seen: list[tuple[str, str, UUID | None]] = []
    store = trace_run.TraceRunFileStore(tmp_path / "trace-runs")
    build = runs.with_trace_run_store(_build("H00", seen, barrier=Barrier(2)), store)

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(lambda run_id: runs.start(_first(run_id), build, _Quiet()), ("a", "b")))

    first, second = store.load("a"), store.load("b")
    assert first is not None and second is not None and first != second
    assert set(seen) == {("a", "start", first), ("b", "start", second)}
    assert tracing.current_run_trace_id() is None


@pytest.mark.usefixtures("saver")
def test_failed_invocation_releases_context_and_retry_uses_same_trace(tmp_path: Path) -> None:
    seen: list[tuple[str, str, UUID | None]] = []
    store = trace_run.TraceRunFileStore(tmp_path / "trace-runs")

    def temporary_failure() -> None:
        raise RetryableError("synthetic temporary failure")

    build = runs.with_trace_run_store(_build("resume", seen, retry=temporary_failure), store)
    with pytest.raises(RetryableError, match="synthetic temporary failure"):
        runs.start(_first("run"), build, _Quiet())
    assert tracing.current_run_trace_id() is None

    resumed = runs.with_trace_run_store(_build("resume", seen, retry=lambda: None), store)
    result = runs.proceed("run", resumed, _Quiet())

    saved = store.load("run")
    assert saved is not None
    assert not result.next
    assert seen == [("run", "start", saved), ("run", "resume", saved)]
    assert tracing.current_run_trace_id() is None
