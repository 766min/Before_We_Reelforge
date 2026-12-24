"""파일럿 실행 순서와 분기. 노드가 하는 일은 밖에서 받아 연결만 한다."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from hashlib import sha256
from itertools import pairwise
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import StateSnapshot, interrupt

from common.exceptions import ManualRequiredError

from .state import Result, State

type Update = dict[str, Any]
type Node = Callable[[State], Update]
type FinalPass = Callable[[State, str, Result], bool]
type RunStatus = Literal["RUNNING", "WAITING", "FAILED", "PUBLISHED", "MANUAL", "STOPPED"]

NODES = (
    *("A01", "P01", "P02", "P04", "P05", "E01", "M01", "M02", "M03"),
    *("S01", "S02", "B01", "V01", "F01", "X01", "C01"),
)
PASS_SCORE = 80


def aggregate(s: State, final_pass: FinalPass) -> Update:
    """이번 회차의 평가를 모아 다음 행동을 정한다. 조건의 순서가 곧 우선순위다."""
    keys = s["expected"]
    count = {"GENERAL": 3, "MASTER": 1}[s["phase"]]
    if len(keys) != count or len(set(keys)) != count:
        raise ManualRequiredError("집계할 후보 수가 맞지 않습니다.")
    results = s.get("results", {})
    rows = {key: results[key] for key in keys if key in results}
    verdicts = {row["verdict"] for row in rows.values()}
    if "VERIFY_TIL" in verdicts:
        return {"eligible_ids": [], "next_action": "VERIFY_TIL"}
    if len(rows) != count or "ERROR" in verdicts:
        raise ManualRequiredError("끝나지 않은 평가가 있습니다.")
    if verdicts == {"HOLD"}:
        return {"eligible_ids": [], "next_action": "CHECK_INPUT"}

    passed = []
    for key, row in rows.items():
        if row["verdict"] == "HOLD":
            continue
        score = row["score"]
        if type(score) is not int or not 0 <= score <= 100:
            raise ManualRequiredError(f"점수가 잘못됐습니다: {key}")
        if final_pass(s, key, row) is True and score >= PASS_SCORE:
            passed.append(key)
    if len(passed) == 1:
        return {
            "eligible_ids": passed,
            "next_action": "PRODUCTION_CHECK",
            "selected_id": passed[0],
            "selection_reason": "AUTO",
            "selected_at": _now(),
        }
    if passed:
        action = "HUMAN_SELECT"
    else:
        action = "NEW_MASTER" if s["phase"] == "GENERAL" else "HUMAN_REVIEW_REQUIRED"
    return {"eligible_ids": passed, "next_action": action}


def approval_digest(s: State) -> str:
    """사람이 확인한 영상과 게시 조건을 묶은 해시. 하나라도 바뀌면 값이 달라진다."""
    target = [
        s["run_id"],
        s["video_id"],
        s["video_version"],
        s["preview_sha256"],
        s["caption"],
        s["channel_id"],
        s["publish_at"],
    ]
    return sha256(json.dumps(target, ensure_ascii=False).encode()).hexdigest()


def select(s: State) -> Update:
    """H01. 답에 담긴 reviewer와 role은 서버가 로그인 정보로 채워야 한다."""
    admin_only = s["next_action"] == "HUMAN_REVIEW_REQUIRED"
    choices = s["expected"] if admin_only else s["eligible_ids"]
    request_id = ":".join((s["run_id"], "H01", *s["expected"]))
    answer = interrupt(
        {
            "stage": "H01",
            "request_id": request_id,
            "choices": choices,
            "admin_only": admin_only,
            "error": s.get("answer_error", ""),
        }
    )
    error = _answer_error(answer, request_id)
    if not error:
        if answer.get("role") not in (("ADMIN",) if admin_only else ("USER", "ADMIN")):
            error = "선택할 권한이 없습니다."
        elif answer.get("selected_id") not in choices:
            error = "고를 수 없는 콘티입니다."
        elif admin_only and not _filled(answer.get("reason")):
            error = "기준 미달 콘티를 고른 이유가 필요합니다."
    if error:
        return {"answer_error": error}
    return {
        "answer_error": "",
        "selected_id": answer["selected_id"],
        "selection_reason": "ADMIN" if admin_only else "HUMAN",
        "selected_by": answer["reviewer"],
        "selector_role": answer["role"],
        "selected_at": _now(),
        "override_reason": answer["reason"] if admin_only else "",
    }


def review(s: State) -> Update:
    """H02. 요청 번호가 승인 해시라서 다른 영상을 보고 보낸 승인은 걸러진다."""
    digest = approval_digest(s)
    answer = interrupt(
        {
            "stage": "H02",
            "request_id": digest,
            "preview_ref": s["preview_ref"],
            "qc": s["qc"],
            "caption": s["caption"],
            "channel_id": s["channel_id"],
            "publish_at": s["publish_at"],
            "error": s.get("answer_error", ""),
        }
    )
    error = _answer_error(answer, digest)
    if not error:
        decision = answer.get("decision")
        if decision not in ("APPROVE", "REJECT"):
            error = "승인이나 반려 중 하나를 골라야 합니다."
        elif decision == "APPROVE" and s["qc"] is not True:
            error = "품질 검사를 통과하지 못한 영상은 승인할 수 없습니다."
        elif decision == "REJECT" and not _filled(answer.get("reason")):
            error = "반려 이유가 필요합니다."
    if error:
        # 이전 승인이 남아 있으면 잘못된 답으로도 예약될 수 있다
        return {"answer_error": error, "approval_digest": ""}
    approved = answer["decision"] == "APPROVE"
    return {
        "answer_error": "",
        "approval_digest": digest if approved else "",
        "reject_reason": "" if approved else answer["reason"],
        "reviewer": answer["reviewer"],
        "decided_at": _now(),
    }


def wait_for_check(s: State) -> Update:
    """LATER. 스케줄러가 next_check_at에 재개하면 V01이 다시 조회한다."""
    interrupt({"stage": "V01", "next_check_at": s.get("next_check_at", "")})
    return {}


def _answer_error(answer: object, request_id: str) -> str:
    # 늦게 온 답이나 두 번 보낸 답은 지금 기다리는 요청과 번호가 다르다
    if not isinstance(answer, dict) or answer.get("request_id") != request_id:
        return "지금 기다리는 요청에 대한 답이 아닙니다."
    return "" if _filled(answer.get("reviewer")) else "누가 답했는지 필요합니다."


def _filled(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _after_review(s: State) -> str:
    if s["answer_error"]:
        return "H02"
    return "S01" if s["approval_digest"] else END


def build_graph(
    nodes: Mapping[str, Node],
    *,
    final_pass: FinalPass,
    can_produce: Callable[[State], bool],
    checkpointer: BaseCheckpointSaver[Any],
) -> CompiledStateGraph[State, None, State, State]:
    """final_pass는 최종 PASS와 필수 조건을, can_produce는 제작 인계 조건을 확인한다."""
    if nodes.keys() != set(NODES):
        raise ValueError(f"노드 구성이 다릅니다: {sorted(nodes.keys() ^ set(NODES))}")

    def evaluate(s: State) -> Update:
        return aggregate(s, final_pass)

    def check(s: State) -> Update:
        # 관리자가 고른 미달 콘티의 제작 허용은 미합의라 통과한 콘티만 넘긴다
        allowed = s["selected_id"] in s["eligible_ids"] and can_produce(s) is True
        return {"production": "PRODUCE" if allowed else "BLOCK"}

    graph = StateGraph(State)
    own: dict[str, Node] = {
        "E02": evaluate,
        "H01": select,
        "CHECK": check,
        "H02": review,
        "LATER": wait_for_check,
    }
    for name, node in {**nodes, **own}.items():
        # LangGraph 타입은 인자 이름까지 state로 고정해 Callable을 받지 않는다
        graph.add_node(name, node)  # type: ignore[call-overload]
    for chain in (
        (START, "A01"),
        ("P01", "P02"),
        ("P04", "E01", "E02"),
        ("P05", "E01"),
        ("M01", "M02", "M03", "H02"),
        ("S01", "S02"),
        ("LATER", "V01"),
        ("F01", END),
        ("C01", END),
    ):
        for a, b in pairwise(chain):
            graph.add_edge(a, b)

    def branch(source: str, choose: Callable[[State], str], *targets: str) -> None:
        graph.add_conditional_edges(source, choose, list(targets))

    branch("A01", lambda s: "P01" if s["intake"] == "NEW" else END, "P01", END)
    branch(
        "P02",
        lambda s: "P04" if s["til_status"] == "READY" and s.get("normalized_ref") else END,
        *("P04", END),
    )
    after_evaluation = {
        "PRODUCTION_CHECK": "CHECK",
        "HUMAN_SELECT": "H01",
        "HUMAN_REVIEW_REQUIRED": "H01",
        "NEW_MASTER": "P05",
        "CHECK_INPUT": END,
        "VERIFY_TIL": END,
    }
    branch("E02", lambda s: after_evaluation[s["next_action"]], "CHECK", "H01", "P05", END)
    branch("H01", lambda s: "H01" if s["answer_error"] else "CHECK", "H01", "CHECK")
    branch("CHECK", lambda s: "M01" if s["production"] == "PRODUCE" else END, "M01", END)
    branch("H02", _after_review, "H02", "S01", END)
    # 승인한 뒤 영상이나 게시 조건이 바뀌었으면 다시 승인받는다
    branch(
        "S02",
        lambda s: "B01" if s["approval_digest"] == approval_digest(s) else "H02",
        *("B01", "H02"),
    )
    # 예약됐는지 모르면 다시 예약하지 않고 사람이 확인한다
    branch("B01", lambda s: "V01" if s.get("buffer_post_id") else "X01", "V01", "X01")
    after_check = {"PUBLISHED": "F01", "PENDING": "LATER"}
    branch("V01", lambda s: after_check.get(s["publication"], "X01"), "F01", "LATER", "X01")
    branch("X01", lambda s: "C01" if s.get("cleanup_verified") is True else END, "C01", END)
    return graph.compile(checkpointer=checkpointer)


def run_status(snapshot: StateSnapshot) -> RunStatus:
    """실행 기록에 남길 상태. 왜 멈췄는지는 State의 값으로 확인한다."""
    if snapshot.interrupts:
        return "WAITING"
    if any(task.error for task in snapshot.tasks):
        return "FAILED"
    if snapshot.next:
        return "RUNNING"
    if snapshot.values.get("publication") == "PUBLISHED":
        return "PUBLISHED"
    if "publication" in snapshot.values and not snapshot.values.get("cleanup_verified"):
        return "MANUAL"
    return "STOPPED"
