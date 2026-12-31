"""실행 하나를 시작하고, 사람의 답으로 재개하고, 꺼진 곳부터 이어 간다. 상태는 DB에 저장한다.

단계마다 시작과 결과를 DB에 남기고, 멈추면 사람이 봐야 할 일을 notifier로 알린다.
영상 검수의 답은 어느 영상의 것인지와 함께 남기고, 남기지 못하면 다음 단계로 가지 않는다.
"""

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot

from adapters import run_records, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError
from common.notifications import Alert, notify
from ports.notifier import Notifier
from ports.tracing import bind_run_trace

from .contracts.publication import PublicationRequest
from .graph import approval_digest, run_status
from .notices import Notice, notice_for
from .state import HumanAnswer, Input, State
from .trace_run import TraceRunStore, trace_for_run

logger = logging.getLogger(__name__)

type Graph = CompiledStateGraph[State, None, State, State]
# 저장소를 받아 build_graph(..., checkpointer=저장소)를 돌려주는 함수
type Build = Callable[[BaseCheckpointSaver[Any]], Graph]


@dataclass(frozen=True)
class _BuildWithTraceRunStore:
    build: Build
    trace_store: TraceRunStore

    def __call__(self, saver: BaseCheckpointSaver[Any]) -> Graph:
        return self.build(saver)


def with_trace_run_store(build: Build, store: TraceRunStore) -> Build:
    """Opt in to execution linkage for a production graph builder."""
    return _BuildWithTraceRunStore(build, store)


class StaleAnswerError(FatalError):
    """이미 처리됐거나 지금 기다리는 요청과 다른 답."""


class RunNotFoundError(FatalError):
    """체크포인트에 실행이 없다."""


def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
    """새 실행을 시작한다. 같은 입력으로 이미 시작했으면 아무것도 하지 않고 지금 상태를 돌려준다."""
    run_id = first["run_id"]
    if not run_id.strip():
        raise FatalError("실행 ID가 필요합니다.")
    with _open(run_id, build, notifier) as (graph, config):
        saved = graph.get_state(config).values
        _check_config(graph, saved or first)
        if not saved:
            return _run(graph, config, first, notifier, build=build, new_run=True)
        if any(saved.get(name) != value for name, value in first.items()):
            raise FatalError(f"같은 실행 ID를 다른 입력으로 시작했습니다: {run_id}")
        return graph.get_state(config)


def answer(
    run_id: str,
    reply: Mapping[str, object],
    build: Build,
    notifier: Notifier,
    *,
    expected_stage: str | None = None,
    check: Callable[[], object] | None = None,
    on_adopted: Callable[[bool], None] | None = None,
    defer_notice: Callable[[Callable[[], None]], None] | None = None,
) -> StateSnapshot:
    """기다리는 요청에 사람의 답을 넣어 재개한다. 이미 처리했거나 다른 요청의 답은 넣지 않는다.

    재개 전에 거절한 답(단계·요청 불일치 등)은 상태·검수 원장·알림 정리를 실행하지 않는다.
    reviewer_id와 role은 부르는 쪽이 로그인 정보로 채운다.
    check는 실행을 잠근 채 답을 넣기 직전에 불러, 그사이 권한이 바뀌었으면 예외를 낸다.
    on_adopted는 채택 저장을 확인한 뒤 제작 시작 기록의 성공 여부를 넘긴다.
    defer_notice를 주면 호출자가 결과를 전달한 뒤 알림을 보낸다.
    """
    notice = None
    try:
        with open_run(run_id) as saver:
            graph: Graph = build(saver)
            config: RunnableConfig = {"configurable": {"thread_id": run_id}}
            waiting = _saved(graph, config, run_id).interrupts
            expected = waiting[0].value.get("request_id") if waiting else None
            stage = waiting[0].value.get("stage") if waiting else None
            if (
                (expected_stage is not None and stage != expected_stage)
                or not expected
                or reply.get("request_id") != expected
            ):
                error = f"지금 기다리는 요청의 답이 아닙니다: {run_id}"
                if expected_stage is not None:
                    raise StaleAnswerError(error)
                raise FatalError(error)
            if check:
                check()
            try:
                return _run(
                    graph,
                    config,
                    Command(resume=dict(reply)),
                    notifier,
                    on_adopted=on_adopted,
                    build=build,
                )
            finally:
                notice = _stopped(graph, config, run_id)
    finally:
        # 전송이 오래 걸려도 그사이 온 답을 막지 않도록 실행의 잠금을 푼 뒤 보낸다
        if notice:
            send = partial(notify, notifier, run_id, notice.alert, notice.details)
            if defer_notice:
                defer_notice(send)
            else:
                send()


def proceed(
    run_id: str,
    build: Build,
    notifier: Notifier,
    *,
    check: Callable[[StateSnapshot], None] | None = None,
    fixed: str | None = None,
) -> StateSnapshot:
    """꺼지거나 일시 오류로 멈춘 실행을 그 단계부터 이어 가고, 게시 확인을 기다리면 다시 확인한다.

    RetryableError가 아닌 오류로 멈췄으면 다시 돌리지 않고 예외를 낸다. 사람의 답을 기다리거나
    끝난 실행은 그대로 둔다. 게시를 다시 확인할 시각이 됐는지는 부르는 쪽이 본다.
    멈춘 단계는 처음부터 다시 돌므로, 외부에 쓰는 노드는 스스로 중복을 막아야 한다.
    check는 실행을 잠근 채 저장된 상태를 받아, 이어 가면 안 될 때 예외를 낸다.
    fixed: 관리자가 원인을 없앤 것을 확인한 저장된 오류 문자열. 오류가 이것 하나일 때만 다시 돌린다.
    """
    with _open(run_id, build, notifier) as (graph, config):
        snapshot = _saved(graph, config, run_id)
        if check:
            check(snapshot)
        if snapshot.interrupts:
            if snapshot.interrupts[0].value.get("stage") != "V01":
                return snapshot
            return _run(graph, config, Command(resume=True), notifier, build=build)
        # 단계가 끝나고 체크포인트를 저장하기 전에 꺼지면 next는 비어도 tasks에 그 단계가 남아 있다
        if not snapshot.tasks:
            return snapshot
        if snapshot.next and run_status(snapshot) == "MANUAL_REQUIRED":
            raise ManualRequiredError(f"사람이 확인해야 이어 갈 수 있는 실행입니다: {run_id}")
        # DB에서 읽은 오류는 repr 문자열이다. 모르는 종류는 다시 돌리지 않는다
        errors = [str(task.error) for task in snapshot.tasks if task.error]
        if errors != [fixed] and not all(e.startswith("RetryableError(") for e in errors):
            raise FatalError(f"다시 시도할 수 없는 오류로 멈춘 실행입니다: {run_id}")
        return _run(graph, config, None, notifier, build=build)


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
        # config만 주면 아직 체크포인트에 들어가지 않은 결과까지 합쳐 보여 준다. 저장된 것만 읽는다
        snapshot = graph.get_state(graph.get_state(config).config)
        if snapshot.values.get("run_id") != run_id:
            return None
        run_records.set_status(run_id, run_status(snapshot))
        _record_answers(run_id, snapshot.values.get("answers", []))
        if not snapshot.next:  # 폐기처럼 다음 단계가 없는 답은 _run에서 남기지 못한다
            try:
                _record_review(cast(State, snapshot.values))
            except Exception:
                logger.warning("영상 검수를 남기지 못함: 실행 ID %s", run_id, exc_info=True)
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
        raise RunNotFoundError(f"저장된 실행이 없습니다: {run_id}")
    if snapshot.values.get("run_id") != run_id:
        raise FatalError(f"저장된 상태가 다른 실행의 것입니다: {run_id}")
    _check_config(graph, snapshot.values)
    return snapshot


def _check_config(graph: Graph, values: Mapping[str, Any]) -> None:
    """그래프를 돌리기 전에 막아야 기다리던 요청이 그대로 남아 맞는 설정으로 답할 수 있다.

    metadata에 config_rev를 넣지 않은 그래프는 대조하지 않는다.
    """
    built = (graph.config or {}).get("metadata", {}).get("config_rev")
    if built is not None and values.get("config_rev") != built:
        raise FatalError("실행을 시작할 때와 설정 버전이 다릅니다.")


def _run(
    graph: Graph,
    config: RunnableConfig,
    value: Any,
    notifier: Notifier,
    *,
    on_adopted: Callable[[bool], None] | None = None,
    build: Build | None = None,
    new_run: bool = False,
) -> StateSnapshot:
    store = build.trace_store if isinstance(build, _BuildWithTraceRunStore) else None
    trace_id = trace_for_run(config["configurable"]["thread_id"], store=store, resume=not new_run)
    with bind_run_trace(trace_id, enabled=store is not None):
        # 기본값은 저장이 끝나기 전에 다음 노드를 시작해, 꺼지면 끝난 노드가 다시 돌 수 있다
        recorded = 0
        for event in graph.stream(value, config, stream_mode="tasks", durability="sync"):
            found = cast(dict[str, Any], event)
            # 다음 단계는 앞 단계의 체크포인트를 저장한 뒤에 실행한다.
            # 따라서 input의 답은 모두 저장된 것이다.
            answers = found.get("input", {}).get("answers", [])
            if len(answers) > recorded:
                _record_answers(config["configurable"]["thread_id"], answers)
                _record_review(found["input"])
                recorded = len(answers)
            if on_adopted and found["name"] == "P04" and "input" in found:
                # H00 답을 적은 뒤에도 ADOPT가 다시 확인을 요구할 수 있다.
                # 같은 실행 잠금 안에서 P04 직전의 확정 판본만 읽는다.
                pinned = graph.get_state(graph.get_state(config).config)
                if not _approved(pinned, config["configurable"]["thread_id"], value.resume):
                    raise FatalError("저장된 채택 결정이 요청과 다릅니다.")
                try:
                    _record(config, found, notifier)
                except Exception:
                    on_adopted(False)
                    raise
                on_adopted(True)
                on_adopted = None
            else:
                _record(config, found, notifier)
    return graph.get_state(config)


def _approved(snapshot: StateSnapshot, run_id: str, reply: Mapping[str, object]) -> bool:
    values = snapshot.values
    answers = values.get("answers", [])
    if not answers or snapshot.next != ("P04",) or values.get("run_id") != run_id:
        return False
    last = answers[-1]
    return bool(
        values.get("til_adoption") == "ADOPTED"
        and last["stage"] == "H00"
        and last["target"] == reply["request_id"]
        and last["decision"] == reply["decision"] == "approve"
        and last["answered_by"] == reply["reviewer_id"]
        and last["feedback"] == reply.get("feedback", "")
    )


def _record(config: RunnableConfig, event: dict[str, Any], notifier: Notifier) -> None:
    """단계 하나의 시작이나 결과를 남긴다. 시작을 남기지 못하면 그 단계를 돌리지 않는다."""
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
    outcome = _outcome(event)
    if outcome["status"] == "SUCCEEDED" and event["result"].get("answers"):
        return  # 사람의 답은 체크포인트에 저장된 뒤에 _record_answers가 남긴다
    try:
        run_records.finished(run_id, node, **outcome)
    except Exception:
        # 단계의 결과는 아직 저장되기 전이다. 여기서 멈추면 이미 한 예약이나 저장을 다시 한다
        logger.warning("단계의 결과를 남기지 못함: 실행 ID %s, %s", run_id, node, exc_info=True)


def _outcome(event: dict[str, Any]) -> dict[str, Any]:
    """예외의 문구는 키나 본문이 섞일 수 있어 남기지 않고 종류만 쓴다."""
    found = event["result"]
    if event["error"]:
        return {"status": "FAILED", "error": type(event["error"]).__name__}
    if event["interrupts"]:
        return {"status": "WAITING"}
    if found.get("unconfirmed") or found.get("publication") == "UNKNOWN":
        return {"status": "UNKNOWN"}
    return {"status": "SUCCEEDED"}


def _record_answers(run_id: str, answers: list[HumanAnswer]) -> None:
    """저장된 답 중 아직 남기지 않은 것을 남긴다. 이미 남긴 기록과 다르면 거기서 멈춘다."""
    try:
        for number, said in enumerate(answers, 1):
            # H01에서 콘티를 고르지 않은 답의 target은 그래프가 확인하지 않은 값이라 남기지 않는다
            unchecked = said["stage"] == "H01" and said["decision"] not in ("select", "reevaluate")
            run_records.answered(
                run_id,
                said["stage"],
                number,
                target="" if unchecked else said["target"],
                decision=said["decision"],
                actor=said["answered_by"],
                answered_at=said["answered_at"],
            )
    except Exception:  # 기록은 다음에 다시 채우면 되지만 제작과 알림은 지금 가야 한다
        logger.warning("사람의 답을 남기지 못함: 실행 ID %s", run_id, exc_info=True)


def review_recorded(s: State) -> bool:
    """영상 검수의 답이 모두 DB에 남았는지. 마지막 답 하나만 없으면 False고, 다시 열면 남긴다.

    남은 기록이 답과 다르거나 지금 State로 채울 수 없으면 ManualRequiredError를 낸다.
    """
    said = _video_answers(s)
    saved = videos.reviews(s["run_id"])
    if (
        len(said) - len(saved) not in (0, 1)
        or not _same_reviews(s, saved, said)
        or not _same_approval(s["run_id"], saved, len(said))
    ):
        raise ManualRequiredError(f"영상 검수의 기록이 저장된 답과 다릅니다: {s['run_id']}")
    if len(saved) == len(said):
        return True
    # 어느 영상인지는 State에만 있어, 영상이 바뀐 뒤에는 채울 수 없다
    if approval_digest(s) != said[-1]["target"]:
        raise ManualRequiredError(f"영상 검수의 답이 지금 영상의 것이 아닙니다: {s['run_id']}")
    return False


def _video_answers(s: State) -> list[HumanAnswer]:
    return [each for each in s.get("answers", []) if each["stage"] == "H02"]


def _same_reviews(s: State, saved: list[videos.Review], said: list[HumanAnswer]) -> bool:
    version = 1
    for number, (row, each) in enumerate(zip(saved, said, strict=False), 1):
        expected = videos.Review(
            s["run_id"],
            number,
            s["video_id"],
            version,
            cast(videos.Decision, each["decision"]),
            each["answered_by"],
            datetime.fromisoformat(each["answered_at"]),
            _reason(each),
            row.request,
        )
        if row != expected or (row.request and row.request.digest() != each["target"]):
            return False
        version += each["decision"] in ("redo_video", "edit_conti")  # 반려하면 새로 만든다
    return True


def _same_approval(run_id: str, saved: list[videos.Review], rounds: int) -> bool:
    """마지막 회차에 저장한 승인 해시가 맞고, 예약이 있으면 마지막 답을 가리키는지."""
    if not saved:
        return True  # 예약은 검수 기록이 있어야 남길 수 있다
    with connect() as conn:
        row = conn.execute(
            "select r.approval_digest, p.review_round from review_records r"
            " left join publications p on p.run_id = r.run_id"
            " where r.run_id = %s and r.review_round = %s",
            (run_id, saved[-1].review_round),
        ).fetchone()
    approved = saved[-1].request
    # 예약한 뒤에는 다시 검수하지 않으므로 옛 승인을 가리키는 예약은 잘못 복원한 것이다
    return row is not None and (
        row[0] == (approved.digest() if approved else None) and row[1] in (None, rounds)
    )


def _reason(said: HumanAnswer) -> str | None:
    return (said["feedback"] or "").strip() or None


def _record_review(s: State) -> None:
    """마지막 영상 검수의 답을 그 영상과 함께 남긴다. 이미 남겼으면 그대로 둔다."""
    if review_recorded(s):
        return
    said = _video_answers(s)
    last = said[-1]
    # 콘티 수정을 고르면 선정이 비워지고 closed_selections로 옮겨진다
    row = s["results"][s["selected_id"] or s["closed_selections"][-1]["selected_id"]]
    video = videos.Video(
        s["run_id"],
        s["video_id"],
        s["video_version"],
        row["candidate_id"],
        row["revision"],
        s["preview_sha256"],
    )
    request = (
        PublicationRequest(
            run_id=video.run_id,
            video_id=video.video_id,
            video_version=video.version,
            video_sha256=video.sha256,
            caption=s["caption"],
            channel_id=s["channel_id"],
            publish_at=s["publish_at"],
            publish_asap=s.get("publish_asap", False),
        )
        if last["decision"] == "approve"
        else None
    )
    videos.add_video(video)
    videos.add_review(
        videos.Review(
            video.run_id,
            len(said),
            video.video_id,
            video.version,
            cast(videos.Decision, last["decision"]),
            last["answered_by"],
            datetime.fromisoformat(last["answered_at"]),
            _reason(last),
            request,
        )
    )
