"""실행 하나를 시작하고, 사람의 답으로 재개하고, 꺼진 곳부터 이어 간다. 상태는 DB에 저장한다.

단계마다 시작과 결과를 DB에 남기고, 멈추면 사람이 봐야 할 일을 notifier로 알린다.
"""

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot

from adapters import run_records
from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError
from common.notifications import Alert, notify
from ports.notifier import Notifier

from .graph import run_status
from .notices import Notice, notice_for
from .state import HumanAnswer, Input, State

logger = logging.getLogger(__name__)

type Graph = CompiledStateGraph[State, None, State, State]
# 저장소를 받아 build_graph(..., checkpointer=저장소)를 돌려주는 함수
type Build = Callable[[BaseCheckpointSaver[Any]], Graph]


def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
    """새 실행을 시작한다. 같은 입력으로 이미 시작했으면 아무것도 하지 않고 지금 상태를 돌려준다."""
    run_id = first["run_id"]
    if not run_id.strip():
        raise FatalError("실행 ID가 필요합니다.")
    with _open(run_id, build, notifier) as (graph, config):
        saved = graph.get_state(config).values
        if not saved:
            return _run(graph, config, first, notifier)
        if any(saved.get(name) != value for name, value in first.items()):
            raise FatalError(f"같은 실행 ID를 다른 입력으로 시작했습니다: {run_id}")
        return graph.get_state(config)


def answer(
    run_id: str, reply: Mapping[str, object], build: Build, notifier: Notifier
) -> StateSnapshot:
    """기다리는 요청에 사람의 답을 넣어 재개한다. 이미 처리했거나 다른 요청의 답은 넣지 않는다.

    reviewer_id와 role은 부르는 쪽이 로그인 정보로 채운다.
    """
    with _open(run_id, build, notifier) as (graph, config):
        waiting = _saved(graph, config, run_id).interrupts
        expected = waiting[0].value.get("request_id") if waiting else None
        if not expected or reply.get("request_id") != expected:
            raise FatalError(f"지금 기다리는 요청의 답이 아닙니다: {run_id}")
        return _run(graph, config, Command(resume=dict(reply)), notifier)


def proceed(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
    """꺼지거나 일시 오류로 멈춘 실행을 그 단계부터 이어 가고, 게시 확인을 기다리면 다시 확인한다.

    RetryableError가 아닌 오류로 멈췄으면 다시 돌리지 않고 예외를 낸다. 사람의 답을 기다리거나
    끝난 실행은 그대로 둔다. 게시를 다시 확인할 시각이 됐는지는 부르는 쪽이 본다.
    멈춘 단계는 처음부터 다시 돌므로, 외부에 쓰는 노드는 스스로 중복을 막아야 한다.
    """
    with _open(run_id, build, notifier) as (graph, config):
        snapshot = _saved(graph, config, run_id)
        if snapshot.interrupts:
            if snapshot.interrupts[0].value.get("stage") != "V01":
                return snapshot
            return _run(graph, config, Command(resume=True), notifier)
        if not snapshot.next:
            return snapshot
        if run_status(snapshot) == "MANUAL_REQUIRED":
            raise ManualRequiredError(f"사람이 확인해야 이어 갈 수 있는 실행입니다: {run_id}")
        # DB에서 읽은 오류는 repr 문자열이다. 모르는 종류는 다시 돌리지 않는다
        errors = [str(task.error) for task in snapshot.tasks if task.error]
        if not all(error.startswith("RetryableError(") for error in errors):
            raise FatalError(f"다시 시도할 수 없는 오류로 멈춘 실행입니다: {run_id}")
        return _run(graph, config, None, notifier)


@contextmanager
def _open(run_id: str, build: Build, notifier: Notifier) -> Iterator[tuple[Graph, RunnableConfig]]:
    notice = None
    try:
        with open_run(run_id) as saver:
            graph: Graph = build(saver)
            config: RunnableConfig = {"configurable": {"thread_id": run_id}}
            try:
                yield graph, config
            finally:
                notice = _stopped(graph, config, run_id)
    finally:
        # 전송이 오래 걸려도 그사이 온 답을 막지 않도록 실행의 잠금을 푼 뒤 보낸다
        if notice:
            notify(notifier, run_id, notice.alert, notice.details)


def _stopped(graph: Graph, config: RunnableConfig, run_id: str) -> Notice | None:
    """멈춘 상태를 남기고, 아직 보내지 않은 알림이 있으면 돌려준다.

    실패해도 원래 오류를 가리지 않는다. 다음에 이 실행을 열 때 다시 남기고 알린다.
    """
    try:
        snapshot = graph.get_state(config)
        if snapshot.values.get("run_id") != run_id:
            return None
        run_records.set_status(run_id, run_status(snapshot))
        # 답을 받은 단계의 결과를 남기지 못했으면 체크포인트에 있는 답으로 채운다
        try:
            for number, said in enumerate(snapshot.values.get("answers", []), 1):
                run_records.finished(run_id, said["stage"], "SUCCEEDED", **_decided(number, said))
        except Exception:  # 기록은 다음에 열 때 채우면 되지만 알림은 지금 가야 한다
            logger.warning("빠진 답을 채우지 못함: 실행 ID %s", run_id, exc_info=True)
        notice = notice_for(snapshot)
        node = snapshot.next[0] if snapshot.next else "END"
        if notice and run_records.claim_notice(run_id, node, notice.key):
            return notice
    except Exception:
        logger.warning("멈춘 상태를 남기지 못함: 실행 ID %s", run_id, exc_info=True)
    return None


def _saved(graph: Graph, config: RunnableConfig, run_id: str) -> StateSnapshot:
    snapshot = graph.get_state(config)
    if not snapshot.values:
        raise FatalError(f"저장된 실행이 없습니다: {run_id}")
    if snapshot.values.get("run_id") != run_id:
        raise FatalError(f"저장된 상태가 다른 실행의 것입니다: {run_id}")
    return snapshot


def _run(graph: Graph, config: RunnableConfig, value: Any, notifier: Notifier) -> StateSnapshot:
    # 기본값은 저장이 끝나기 전에 다음 노드를 시작해, 꺼지면 끝난 노드가 다시 돌 수 있다
    answered = 0
    for event in graph.stream(value, config, stream_mode="tasks", durability="sync"):
        found = cast(dict[str, Any], event)
        if "input" in found:
            answered = len(found["input"].get("answers", []))
        _record(config, found, answered, notifier)
    return graph.get_state(config)


def _record(
    config: RunnableConfig, event: dict[str, Any], answered: int, notifier: Notifier
) -> None:
    """단계 하나의 시작이나 결과를 남긴다. 시작을 남기지 못하면 그 단계를 돌리지 않는다.

    answered는 이 단계를 시작할 때까지 받아들인 답의 수다.
    """
    run_id, node = config["configurable"]["thread_id"], event["name"]
    if "input" in event:
        now = StateSnapshot(event["input"], (node,), config, None, None, None, (), ())
        run_records.started(run_id, node, run_status(now))
        # 제작에 들어가면 콘티가 정해진 것이다. 영상만 다시 만들 때는 콘티가 같아 알리지 않는다
        if node == "M01":
            key = f"STORYBOARD_SELECTED:{event['input']['selected_id']}"
            try:
                if run_records.claim_notice(run_id, node, key):
                    notify(notifier, run_id, Alert.STORYBOARD_SELECTED)
            except Exception:
                logger.warning("콘티 확정 알림을 남기지 못함: 실행 ID %s", run_id, exc_info=True)
        return
    try:
        run_records.finished(run_id, node, **_outcome(event, answered))
    except Exception:
        # 단계의 결과는 아직 저장되기 전이다. 여기서 멈추면 이미 한 예약이나 저장을 다시 한다
        logger.warning("단계의 결과를 남기지 못함: 실행 ID %s, %s", run_id, node, exc_info=True)


def _outcome(event: dict[str, Any], answered: int) -> dict[str, Any]:
    """예외의 문구는 키나 본문이 섞일 수 있어 남기지 않고 종류만 쓴다."""
    found = event["result"]
    if event["error"]:
        return {"status": "FAILED", "error": type(event["error"]).__name__}
    if event["interrupts"]:
        return {"status": "WAITING"}
    if found.get("unconfirmed") or found.get("publication") == "UNKNOWN":
        return {"status": "UNKNOWN"}
    # 받아들인 답만 answers에 담긴다
    said = _decided(answered + 1, found["answers"][-1]) if found.get("answers") else {}
    return {"status": "SUCCEEDED", **said}


def _decided(number: int, said: HumanAnswer) -> dict[str, Any]:
    # H01에서 콘티를 고르지 않은 답의 target은 그래프가 확인하지 않은 값이라 남기지 않는다
    unchecked = said["stage"] == "H01" and said["decision"] not in ("select", "reevaluate")
    return {
        "answer_no": number,
        "target": "" if unchecked else said["target"],
        "decision": said["decision"],
        "actor": said["answered_by"],
        "answered_at": said["answered_at"],
    }
