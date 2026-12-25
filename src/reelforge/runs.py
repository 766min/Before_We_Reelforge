"""실행 하나를 시작하고, 사람의 답으로 재개하고, 꺼진 곳부터 이어 간다. 상태는 DB에 저장한다."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot

from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError

from .graph import run_status
from .state import Input, State

type Graph = CompiledStateGraph[State, None, State, State]
# 저장소를 받아 build_graph(..., checkpointer=저장소)를 돌려주는 함수
type Build = Callable[[BaseCheckpointSaver[Any]], Graph]


def start(first: Input, build: Build) -> StateSnapshot:
    """새 실행을 시작한다. 같은 입력으로 이미 시작했으면 아무것도 하지 않고 지금 상태를 돌려준다."""
    run_id = first["run_id"]
    if not run_id.strip():
        raise FatalError("실행 ID가 필요합니다.")
    with _open(run_id, build) as (graph, config):
        saved = graph.get_state(config).values
        if not saved:
            return _run(graph, config, first)
        if any(saved.get(name) != value for name, value in first.items()):
            raise FatalError(f"같은 실행 ID를 다른 입력으로 시작했습니다: {run_id}")
        return graph.get_state(config)


def answer(run_id: str, reply: Mapping[str, object], build: Build) -> StateSnapshot:
    """기다리는 요청에 사람의 답을 넣어 재개한다. 이미 처리했거나 다른 요청의 답은 넣지 않는다.

    reviewer_id와 role은 부르는 쪽이 로그인 정보로 채운다.
    """
    with _open(run_id, build) as (graph, config):
        waiting = _saved(graph, config, run_id).interrupts
        expected = waiting[0].value.get("request_id") if waiting else None
        if not expected or reply.get("request_id") != expected:
            raise FatalError(f"지금 기다리는 요청의 답이 아닙니다: {run_id}")
        return _run(graph, config, Command(resume=dict(reply)))


def proceed(run_id: str, build: Build) -> StateSnapshot:
    """꺼지거나 일시 오류로 멈춘 실행을 그 단계부터 이어 가고, 게시 확인을 기다리면 다시 확인한다.

    RetryableError가 아닌 오류로 멈췄으면 다시 돌리지 않고 예외를 낸다. 사람의 답을 기다리거나
    끝난 실행은 그대로 둔다. 게시를 다시 확인할 시각이 됐는지는 부르는 쪽이 본다.
    멈춘 단계는 처음부터 다시 돌므로, 외부에 쓰는 노드는 스스로 중복을 막아야 한다.
    """
    with _open(run_id, build) as (graph, config):
        snapshot = _saved(graph, config, run_id)
        if snapshot.interrupts:
            if snapshot.interrupts[0].value.get("stage") != "V01":
                return snapshot
            return _run(graph, config, Command(resume=True))
        if not snapshot.next:
            return snapshot
        if run_status(snapshot) == "MANUAL_REQUIRED":
            raise ManualRequiredError(f"사람이 확인해야 이어 갈 수 있는 실행입니다: {run_id}")
        # DB에서 읽은 오류는 repr 문자열이다. 모르는 종류는 다시 돌리지 않는다
        errors = [str(task.error) for task in snapshot.tasks if task.error]
        if not all(error.startswith("RetryableError(") for error in errors):
            raise FatalError(f"다시 시도할 수 없는 오류로 멈춘 실행입니다: {run_id}")
        return _run(graph, config, None)


@contextmanager
def _open(run_id: str, build: Build) -> Iterator[tuple[Graph, RunnableConfig]]:
    with open_run(run_id) as saver:
        yield build(saver), {"configurable": {"thread_id": run_id}}


def _saved(graph: Graph, config: RunnableConfig, run_id: str) -> StateSnapshot:
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise FatalError(f"저장된 실행이 없습니다: {run_id}")
    if snapshot.values.get("run_id") != run_id:
        raise FatalError(f"저장된 상태가 다른 실행의 것입니다: {run_id}")
    return snapshot


def _run(graph: Graph, config: RunnableConfig, value: Any) -> StateSnapshot:
    # 기본값은 저장이 끝나기 전에 다음 노드를 시작해, 꺼지면 끝난 노드가 다시 돌 수 있다
    graph.invoke(value, config, durability="sync")
    return graph.get_state(config)
