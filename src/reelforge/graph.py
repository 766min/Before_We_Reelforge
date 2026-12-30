"""파일럿 실행 순서와 분기. 노드가 하는 일은 밖에서 받아 연결만 한다."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from itertools import pairwise
from typing import Any, Literal, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, StateSnapshot, interrupt
from pydantic import TypeAdapter, ValidationError

from common.exceptions import DoesNotFitError, ManualRequiredError, RetryableError
from ports.publisher import SEND_MARGIN

from . import adoption_ids
from .contracts.base import Sha256
from .evaluation.scoring import Decision
from .state import (
    AdoptionBasis,
    AdoptionCheck,
    AdoptionTarget,
    HumanAnswer,
    Result,
    Selection,
    State,
)

type Update = dict[str, Any]
type Node = Callable[[State], Update]
type OwnNode = Callable[[State], Update | Command[str]]
type Judge = Callable[[State, str, Result], Decision]
type RunStatus = Literal[
    "DRAFT",
    "PENDING_SELECT",
    "RENDERING",
    "PENDING_APPROVAL",
    "SCHEDULED",
    "PUBLISHING",
    "PUBLISHED",
    "HELD",
    "DISCARDED",
    "FAILED",
    "COMPENSATED",
    "MANUAL_REQUIRED",
]

NODES = (
    *("A01", "P01", "P02", "P04", "P05", "E01", "M01", "M02", "M03"),
    *("S01", "S02", "B01", "V01", "F01", "X01", "C01"),
)
PASS_SCORE = 80
NOT_APPROVED = {"approval_digest": "", "reviewer_id": "", "reviewed_at": ""}
# 결과를 모르면 다시 부르면 안 되는 노드와, 됐다고 확인할 때 필요한 외부 ID
CONFIRM_IDS = {"S01": "drive_file_id", "S02": "notion_id", "F01": "", "C01": ""}
# evals/v2/evaluation.yaml의 상한
MAX_REVISIONS = 1
MAX_EVALUATIONS = 2
MAX_MASTER_EVALUATIONS = 3
# docs/storyboard/flow-nodes-state.md의 상한
MAX_RESELECTS = 2
MAX_VIDEO_RETRIES = 2
# 한 번 실행하거나 재개할 때 도는 노드 수. 보류는 평가 상한에 세지 않아 재평가가 끝없이 올 수 있다
MAX_STEPS = 100
# E02가 콘티를 새로 쓰게 하는 next_action
WRITES_STORYBOARD = frozenset({"FINISH_ORDINARY", "REVISE_MASTER", "NEW_MASTER"})


def aggregate(s: State, judge: Judge, can_override: Callable[[State, str], bool]) -> Update:
    """이번 회차의 평가를 모아 다음 행동을 정한다. 조건의 순서가 곧 우선순위다."""
    keys = s["expected"]
    general = s["phase"] == "GENERAL"
    count = 3 if general else 1
    if len(keys) != count or len(set(keys)) != count:
        raise ManualRequiredError("집계할 후보 수가 맞지 않습니다.")
    if set(keys) & set(s.get("to_revise", [])):
        # 이전 버전의 평가를 고친 콘티에 쓰면 안 된다
        raise ManualRequiredError("고치기로 한 콘티가 새 버전으로 바뀌지 않았습니다.")
    results = s.get("results", {})
    rows = {key: results[key] for key in keys if key in results}
    verdicts = {row["verdict"] for row in rows.values()}
    done: Update = {"eligible_ids": [], "override_ids": [], "to_revise": []}
    if "VERIFY_TIL" in verdicts:
        return {**done, "next_action": "VERIFY_TIL"}
    if len(rows) != count or "ERROR" in verdicts:
        raise ManualRequiredError("끝나지 않은 평가가 있습니다.")
    held = _held_edit(s)
    decisions = {
        key: _decision(s, key, row, judge) for key, row in rows.items() if row["verdict"] != "HOLD"
    }
    passed = [key for key, decision in decisions.items() if decision == "PASS"]
    if held or s.get("next_action") == "OVER_LIMIT":
        # 관리자가 답하기 전에는 다른 콘티를 고르거나 고치지 않고 마스터도 부르지 않는다
        waiting = "EDIT_ON_HOLD" if held else "OVER_LIMIT"
        return {**done, "eligible_ids": passed, "next_action": waiting}
    if verdicts == {"HOLD"}:
        return {**done, "next_action": "CHECK_INPUT"}
    revise = [key for key, decision in decisions.items() if decision == "REVISE"]
    if general:
        counts = s.get("revision_counts", {})
        revise = [
            key
            for key in revise
            if counts.get(rows[key]["candidate_id"], 0) < MAX_REVISIONS
            and _evaluations(s, rows[key]) < MAX_EVALUATIONS
        ]
        if revise:
            used = {rows[key]["candidate_id"]: MAX_REVISIONS for key in revise}
            return {
                **done,
                "to_revise": revise,
                "revision_counts": {**counts, **used},
                "next_action": "FINISH_ORDINARY",
            }
    elif revise and _evaluations(s, rows[revise[0]]) < MAX_MASTER_EVALUATIONS:
        return {
            **done,
            "to_revise": revise,
            "master_revision_count": s["master_revision_count"] + 1,
            "next_action": "REVISE_MASTER",
        }

    top = max((rows[key]["score"] or 0 for key in passed), default=0)
    best = [key for key in passed if rows[key]["score"] == top]
    # 고친 일반 콘티가 떨어져 마스터로 넘어왔으면 그 콘티는 더 찾지 않는다
    edited = _edited(s) if general else ""
    # 고치게 한 콘티는 통과하면 점수를 비교하지 않고 쓰고, 떨어지면 다른 콘티로 바로 제작하지 않는다
    chosen = [key for key in passed if rows[key]["candidate_id"] == edited] if edited else best
    if len(chosen) == 1:
        # 통과작이 더 있는데 고친 콘티를 쓰는 것은 점수가 아니라 수정을 요청한 관리자의 결정이다
        edits = [a for a in s.get("answers", []) if a["decision"] == "edit_conti"]
        editor = edits[-1] if edited and len(passed) > 1 else None
        basis = "HUMAN_CHOICE" if editor else "SINGLE_PASS" if len(passed) == 1 else "TOP_SCORE"
        return {
            **done,
            "eligible_ids": passed,
            "next_action": "PRODUCTION_CHECK",
            "selected_id": chosen[0],
            "basis": basis,
            "selected_at": _now(),
            "selected_by": editor["answered_by"] if editor else None,
            "role": editor["role"] if editor else None,
            "override_reason": "",
        }
    if passed:
        # 동점이면 최고점끼리만, 고친 콘티가 떨어졌으면 통과한 콘티 모두에서 관리자가 고른다
        choices = passed if edited else best
        return {**done, "eligible_ids": choices, "next_action": "HUMAN_SELECT"}
    if general:
        return {**done, "master_revision_count": 1, "next_action": "NEW_MASTER"}
    override = [key for key in decisions if can_override(s, key) is True]
    return {**done, "override_ids": override, "next_action": "HUMAN_REVIEW_REQUIRED"}


def _evaluations(s: State, row: Result) -> int:
    """이 후보의 유효 평가 횟수. 보류와 사람이 요청한 수정은 세지 않는다."""
    if s["phase"] == "MASTER":
        written = s["master_revision_count"]
    else:
        written = 1 + s.get("revision_counts", {}).get(row["candidate_id"], 0)
    scored = [
        old["revision"]
        for old in s["results"].values()
        if old["candidate_id"] == row["candidate_id"] and old["verdict"] == "SCORED"
    ]
    # 같은 버전을 다시 채점한 만큼 더한다
    ledger = (
        old.get("scored_evaluation_counts", {})
        for old in s["results"].values()
        if old["candidate_id"] == row["candidate_id"]
    )
    return written + max(
        len(scored) - len(set(scored)),
        *(sum(max(0, count - 1) for count in counts.values()) for counts in ledger),
    )


def _over_limit(s: State, found: Mapping[str, Result]) -> bool:
    """이 평가들을 더하면 유효 평가 상한을 넘는지 본다."""
    after: State = {**s, "results": {**s["results"], **found}}
    limit = MAX_EVALUATIONS if s["phase"] == "GENERAL" else MAX_MASTER_EVALUATIONS
    return any(_evaluations(after, row) > limit for row in found.values())


def _edited(s: State) -> str:
    """관리자가 방금 고치게 한 콘티의 후보 ID. 없으면 빈 문자열."""
    # 이력만 보면 세 편을 새로 만든 뒤에도 다시 묻게 된다
    if s.get("decision") not in ("edit_conti", "reevaluate"):
        return ""
    return s["results"][s["closed_selections"][-1]["selected_id"]]["candidate_id"]


def _held_edit(s: State) -> str:
    """관리자가 고치게 했는데 자료가 부족해 보류된 콘티의 키. 없으면 빈 문자열."""
    edited = _edited(s)
    rows = {key: s["results"][key] for key in s["expected"]}
    held = (k for k, r in rows.items() if r["candidate_id"] == edited and r["verdict"] == "HOLD")
    return next(held, "")


def _score_change(s: State) -> dict[str, int | None] | None:
    """관리자가 고치게 한 콘티의 수정 전후 점수. 고친 콘티가 아니면 None."""
    asked = [a["decision"] for a in s["answers"] if a["decision"] in ("edit_conti", "regenerate")]
    if asked[-1:] != ["edit_conti"]:
        return None
    now = s["results"][s["selected_id"]]
    for closed in reversed(s["closed_selections"]):
        before = s["results"][closed["selected_id"]]
        # 버전이 같으면 고친 것이 아니라 재평가로 끝난 선정이다
        if before["candidate_id"] == now["candidate_id"] and before["revision"] < now["revision"]:
            return {"before": before["score"], "after": now["score"]}
    return None


def _decision(s: State, key: str, row: Result, judge: Judge) -> Decision:
    score = row["score"]
    if type(score) is not int or not 0 <= score <= 100:
        raise ManualRequiredError(f"점수가 잘못됐습니다: {key}")
    decision = judge(s, key, row)
    if decision not in ("PASS", "REVISE", "EXCLUDE") or (decision == "PASS" and score < PASS_SCORE):
        raise ManualRequiredError(f"점수와 최종 판정이 맞지 않습니다: {key}")
    return decision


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
    if s.get("publish_asap"):
        target.append("asap")
    return sha256(json.dumps(target, ensure_ascii=False).encode()).hexdigest()


def adopt(
    s: State,
    check: Callable[[State], AdoptionCheck],
    save: Callable[[AdoptionTarget], None],
) -> Update:
    """ADOPT. P04로 가기 직전에 채택을 확인한다. 관리자가 승인하거나 반려한 뒤에도 다시 돈다."""
    answers = s.get("answers", [])
    if answers and answers[-1]["decision"] == "reject":
        # 답이 체크포인트에 남은 뒤라, 저장하다 끊겨도 같은 사유와 시각으로 다시 저장한다
        save(_adoption_target(s, s["til_evaluation_id"], s["til_basis_sha256"], s["til_basis"]))
        return {"til_adoption": "REJECTED"}
    if not _is_sha256(s.get("til_sha256")):
        reason = "P02가 남긴 파일 해시가 없거나 형식이 다릅니다."
        return {"til_adoption": "BLOCK", "til_reason": reason}
    found = check(s)
    result, reason, evaluation_id = found["result"], found["reason"], found["evaluation_id"]
    basis = found.get("basis_sha256", "")
    if result != "BLOCK":
        if not _filled(evaluation_id) or found["sha256"] != s["til_sha256"]:
            result, reason = "BLOCK", "평가 기록이 없거나 파일이 평가한 때와 다릅니다."
        elif not _is_sha256(basis):
            result, reason = "BLOCK", "무엇을 보고 판단했는지 확인할 수 없습니다."
        elif result == "ADOPTED" and (
            s.get("til_evaluation_id", evaluation_id) != evaluation_id
            or s.get("til_basis_sha256", basis) != basis
        ):
            result, reason = "ASK", "관리자에게 물은 뒤 평가나 비교 근거가 바뀌었습니다."
    if result == "ADOPTED":
        # 대조하기 전에 저장하면 P04를 막아도 잘못된 채택 기록이 남는다
        save(_adoption_target(s, evaluation_id, basis, found["basis"]))
    return {
        "til_adoption": result,
        "til_evaluation_id": evaluation_id,
        "til_basis_sha256": basis,
        "til_basis": found["basis"],
        "til_reason": reason,
    }


def _adoption_target(
    s: State, evaluation_id: str, basis_sha256: str, basis: AdoptionBasis | None
) -> AdoptionTarget:
    answers = s.get("answers", [])
    return {
        "run_id": s["run_id"],
        "normalized_ref": s["normalized_ref"],
        "evaluation_id": evaluation_id,
        "sha256": s["til_sha256"],
        "basis_sha256": basis_sha256,
        "basis": basis,
        # ADOPT까지는 H00에서만 답을 받으므로 마지막 답이 이 대상의 승인이나 반려다
        "approval": answers[-1] if answers else None,
    }


def check_til(s: State) -> Command[str]:
    """H00. 답을 남기고 ADOPT로 돌아간다. 승인은 거기서 다시 확인하고 반려는 저장한 뒤 끝낸다.

    role은 H01처럼 서버가 채운다.
    """
    round_ = s.get("review_round", 0)
    request_id = adoption_ids.request_id(
        run_id=s["run_id"],
        normalized_ref=s["normalized_ref"],
        evaluation_id=s["til_evaluation_id"],
        sha256=s["til_sha256"],
        basis_sha256=s["til_basis_sha256"],
        review_round=round_,
    )
    answer = interrupt(
        {
            "stage": "H00",
            "request_id": request_id,
            "reason": s["til_reason"],
            "normalized_ref": s["normalized_ref"],
            "evaluation_id": s["til_evaluation_id"],
            "sha256": s["til_sha256"],
            "basis_sha256": s["til_basis_sha256"],
            "error": s.get("answer_error", ""),
        }
    )
    error = _answer_error(answer, request_id, ("approve", "reject"))
    if not error:
        if answer.get("role") != "ADMIN":
            error = "TIL을 확인할 권한이 없습니다."
        elif answer["decision"] == "reject" and not _filled(answer.get("feedback")):
            error = "반려 이유가 필요합니다."
    if error:
        return Command(update={"answer_error": error}, goto="H00")
    update: Update = {
        "answer_error": "",
        "answers": [_record("H00", request_id, answer)],
        "review_round": round_ + 1,
    }
    return Command(update=update, goto="ADOPT")


def select(
    s: State,
    can_override: Callable[[State, str], bool] | None = None,
    reevaluated: Callable[[State], Mapping[str, Result]] | None = None,
) -> Update:
    """H01. 답에 담긴 reviewer_id와 role은 서버가 로그인 정보로 채워야 한다."""
    override = s["next_action"] == "HUMAN_REVIEW_REQUIRED"
    choices = s["override_ids"] if override else s["eligible_ids"]
    reselects = s.get("reselect_count", 0)
    held = _held_edit(s)
    # 다시 채점하면 상한을 넘는 콘티는 다시 평가하지 않는다
    if held:
        row = s["results"][held]
        counts = row.get("scored_evaluation_counts", {})
        revision = row["revision"]
        projected: Result = {
            **row,
            "verdict": "SCORED",
            "scored_evaluation_counts": {**counts, revision: counts.get(revision, 0) + 1},
        }
        if _over_limit(s, {held: projected}):
            held = ""
    # 마스터를 사람이 다시 쓰게 하는 범위는 아직 정하지 않았다
    can_regenerate = s["next_action"] == "HUMAN_SELECT" and reselects < MAX_RESELECTS
    request_id = ":".join((s["run_id"], "H01", *s["expected"]))
    answer = interrupt(
        {
            "stage": "H01",
            "request_id": request_id,
            "reason": s["next_action"],
            # 비어 있지 않을 때만 자료를 채운 뒤 reevaluate로 다시 평가하게 할 수 있다
            "held_id": held,
            "choices": choices,
            "override": override,
            "can_regenerate": can_regenerate,
            "error": s.get("answer_error", ""),
        }
    )
    decisions = (
        *("select", "discard"),
        *(("regenerate",) if can_regenerate else ()),
        *(("reevaluate",) if held else ()),
    )
    error = _answer_error(answer, request_id, decisions)
    if (
        not error
        and override
        and answer.get("decision") == "select"
        and answer.get("role") == "ADMIN"
        and answer.get("selected_id") in choices
        and reevaluated is not None
    ):
        if found := reevaluated(s):
            return {
                "answer_error": "",
                "decision": "reaggregate",
                **_select_again(s, found, close_selection=False),
            }
    if not error:
        if answer.get("role") != "ADMIN":
            error = "콘티를 정할 권한이 없습니다."
        elif answer["decision"] == "select" and answer.get("selected_id") not in choices:
            error = "고를 수 없는 콘티입니다."
        elif (
            override
            and answer["decision"] == "select"
            and can_override is not None
            and can_override(s, answer["selected_id"]) is not True
        ):
            error = "고를 수 없는 콘티입니다."
        elif override and not _filled(answer.get("feedback")):
            error = "기준 미달 콘티를 정한 이유가 필요합니다."
    if error:
        return {"answer_error": error}
    if answer["decision"] == "reevaluate" and reevaluated is not None and reevaluated(s):
        raise ManualRequiredError("관리자 답변 중 새 평가가 저장됐습니다.")
    target = held if answer["decision"] == "reevaluate" else answer.get("selected_id", "")
    update: Update = {
        "answer_error": "",
        "decision": answer["decision"],
        "feedback": answer.get("feedback", ""),
        "answers": [_record("H01", target, answer)],
    }
    if answer["decision"] == "regenerate":
        update |= {"to_revise": s["expected"], "reselect_count": reselects + 1}
    elif answer["decision"] == "reevaluate":
        # E01은 results에 없는 키만 평가하므로 같은 버전에 아직 쓰지 않은 키를 준다
        new = f"{held}:H01"
        while new in s["results"] or new in s.get("candidates", {}):
            new += ":H01"
        update |= _replace_keys(s, {held: new})
    elif answer["decision"] == "select":
        update |= {
            "selected_id": answer["selected_id"],
            "basis": "ADMIN_OVERRIDE" if override else "HUMAN_CHOICE",
            "selected_by": answer["reviewer_id"],
            "role": answer["role"],
            "selected_at": _now(),
            "override_reason": answer["feedback"] if override else "",
        }
    return update


def review(s: State) -> Update:
    """H02. 요청 번호에 승인 해시가 들어 있어 다른 영상을 보고 보낸 답은 걸러진다.

    승인하면서 publish_at을 보내면 그 시각으로 바꿔 승인한다. role은 H01처럼 서버가 채운다.
    """
    digest = approval_digest(s)
    retries = s.get("video_retry", 0)
    round_ = s.get("review_round", 0)
    request_id = f"{digest}:{round_}"
    can_retry = retries < MAX_VIDEO_RETRIES
    answer = interrupt(
        {
            "stage": "H02",
            "request_id": request_id,
            "preview_ref": s["preview_ref"],
            "qc": s["qc"],
            "score_change": _score_change(s),
            "caption": s["caption"],
            "channel_id": s["channel_id"],
            "publish_at": s["publish_at"],
            # 참이면 승인할 때 새 시각을 받아야 한다
            "publish_at_passed": bool(s.get("publish_asap")) or not _future(s["publish_at"]),
            "can_retry": can_retry,
            "error": s.get("answer_error", ""),
        }
    )
    decisions = ("approve", "discard", *(("redo_video", "edit_conti") if can_retry else ()))
    error = _answer_error(answer, request_id, decisions)
    publish_at = ""
    asap = answer.get("publish_at") == "asap" if not error else False
    if not error:
        approves = answer["decision"] == "approve"
        # 다시 만들면 제작 비용이 또 들어 관리자만 정한다
        if answer.get("role") not in (("USER", "ADMIN") if approves else ("ADMIN",)):
            error = "영상을 승인하거나 반려할 권한이 없습니다."
        elif approves:
            # 바로 올리기는 예약 시각 없이 게시한다. 승인 해시에는 승인한 때를 남긴다.
            publish_at = (
                datetime.now(UTC).replace(microsecond=0).isoformat()
                if asap
                else _future(answer.get("publish_at", s["publish_at"]), SEND_MARGIN)
            )
            if s["qc"] is not True:
                error = "품질 검사를 통과하지 못한 영상은 승인할 수 없습니다."
            elif not publish_at:
                error = "게시 시각은 시간대가 있는 1분 뒤 이후의 미래 시각이어야 합니다."
        elif not _filled(answer.get("feedback")):
            error = "반려 이유가 필요합니다."
    # 이전 승인이 남아 있으면 반려하거나 잘못 답해도 예약될 수 있다
    if error:
        return {**NOT_APPROVED, "answer_error": error}
    if answer["decision"] == "approve":
        digest = approval_digest({**s, "publish_at": publish_at, "publish_asap": asap})
    record = _record("H02", digest, answer)
    if asap and answer["decision"] == "approve":
        record["answered_at"] = publish_at
    update: Update = {
        **NOT_APPROVED,
        "answer_error": "",
        "decision": answer["decision"],
        "feedback": answer.get("feedback", ""),
        "answers": [record],
        "review_round": round_ + 1,
    }
    if answer["decision"] == "approve":
        update |= {
            "publish_at": publish_at,
            "publish_asap": asap,
            "scheduled_at": "",
            "approval_digest": digest,
            "reviewer_id": record["answered_by"],
            "reviewed_at": record["answered_at"],
        }
    if answer["decision"] in ("redo_video", "edit_conti"):
        # 옛 영상의 저장 ID가 남으면 새 영상을 저장하지 않고 옛 파일로 이어 갈 수 있다
        update |= {"video_retry": retries + 1, "drive_file_id": "", "notion_id": ""}
    if answer["decision"] == "edit_conti":
        update |= _edit_selected(s)
    return update


def _close_selection(s: State) -> Update:
    closed: Selection = {
        "selected_id": s["selected_id"],
        "basis": s["basis"],
        "selected_by": s["selected_by"],
        "role": s["role"],
        "selected_at": s["selected_at"],
        "override_reason": s["override_reason"],
    }
    return {"selected_id": "", "closed_selections": [*s.get("closed_selections", []), closed]}


def _replace_keys(s: State, new: Mapping[str, str]) -> Update:
    """같은 버전을 다시 평가한 키로 바꾼다. 대본은 그대로라 참조도 이어 준다."""
    scripts = s.get("candidates", {})
    return {
        "expected": [new.get(key, key) for key in s["expected"]],
        "candidates": {**scripts, **{new[key]: scripts[key] for key in new if key in scripts}},
    }


def _select_again(s: State, found: Mapping[str, Result], *, close_selection: bool = True) -> Update:
    """고른 뒤 나온 재평가로 바꿔 E02에서 다시 고르게 한다. 이전 평가와 선정은 남긴다."""
    old = {
        (s["results"][key]["candidate_id"], s["results"][key]["revision"]): key
        for key in s["expected"]
    }
    new = {(row["candidate_id"], row["revision"]): key for key, row in found.items()}
    if len(new) != len(found) or not new.keys() <= old.keys() or found.keys() & s["results"].keys():
        raise ManualRequiredError("재평가 기록이 지금 후보와 맞지 않습니다.")
    ids = {row["evaluation_id"] for row in found.values()}
    used = {row["evaluation_id"] for row in s["results"].values()}
    if len(ids) != len(found) or "" in ids or ids & used:
        raise ManualRequiredError("재평가 기록의 평가 ID가 없거나 이미 쓴 것입니다.")
    update: Update = {
        "results": dict(found),
        **_replace_keys(s, {old[target]: key for target, key in new.items()}),
        **(_close_selection(s) if close_selection else {}),
    }
    # 이 표시는 남아서, 관리자가 고른 뒤 재평가가 또 와도 자동으로 정하지 않고 다시 묻는다
    if _over_limit(s, found):
        update["next_action"] = "OVER_LIMIT"
    return update


def wait_for_check(s: State) -> Update:
    """LATER. 스케줄러가 next_check_at에 재개하면 V01이 다시 조회한다."""
    interrupt({"stage": "V01", "next_check_at": s.get("next_check_at", "")})
    return {}


def _unknown_if_manual(node: Node) -> Node:
    """예약이나 게시 결과를 모르면 재개할 때 그 노드를 다시 부르지 않도록 X01로 보낸다."""

    def run(s: State) -> Update:
        try:
            return node(s)
        except ManualRequiredError as error:
            return {"publication": "UNKNOWN", "publication_error": str(error)}

    return run


def _confirm_if_manual(name: str, node: Node) -> Node:
    """실패로 두면 재개할 때 또 쓰므로, 정상으로 끝내고 CONFIRM에서 기다리게 한다."""

    def run(s: State) -> Update:
        try:
            return {**node(s), "unconfirmed": ""}
        except ManualRequiredError as error:
            return {"unconfirmed": name, "unconfirmed_error": str(error)}

    return run


def confirm(s: State) -> Command[str]:
    """CONFIRM. 관리자가 외부 서비스를 직접 확인한 결과로만 이어 간다."""
    name = s["unconfirmed"]
    round_ = s.get("review_round", 0)
    request_id = f"{s['run_id']}:{name}:{round_}"
    answer = interrupt(
        {
            "stage": "CONFIRM",
            "request_id": request_id,
            "node": name,
            "reason": s["unconfirmed_error"],
            "needs": CONFIRM_IDS[name],
            "error": s.get("answer_error", ""),
        }
    )
    error = _answer_error(answer, request_id, ("done", "not_done"))
    needs = CONFIRM_IDS[name]
    if not error:
        if answer.get("role") != "ADMIN":
            error = "확인할 권한이 없습니다."
        elif not _filled(answer.get("feedback")):
            error = "무엇을 보고 확인했는지 필요합니다."
        elif answer["decision"] == "done":
            if needs and not _filled(answer.get(needs)):
                error = f"확인한 {needs}가 필요합니다."
            elif name == "S01" and answer.get("sha256") != s["preview_sha256"]:
                error = "저장된 파일이 승인한 영상과 다릅니다."
    if error:
        return Command(update={"answer_error": error}, goto="CONFIRM")
    update: Update = {
        "answer_error": "",
        "unconfirmed": "",
        "unconfirmed_error": "",
        "answers": [_record("CONFIRM", name, answer)],
        "review_round": round_ + 1,
    }
    if answer["decision"] == "not_done":
        return Command(update=update, goto=name)
    if needs:
        update[needs] = answer[needs]
    return Command(update=update, goto=_after_write(name, s))


def _after_write(name: str, s: State) -> str:
    if name == "S01":
        return "S02"
    if name == "S02":
        # 승인한 뒤 영상이나 게시 조건이 바뀌었거나 게시 시각이 지났으면 다시 승인받는다
        same = s["approval_digest"] == approval_digest(s)
        return "B01" if same and (s.get("publish_asap") or _future(s["publish_at"])) else "H02"
    return END


def _after_write_or_confirm(name: str, s: State) -> str:
    return "CONFIRM" if s["unconfirmed"] else _after_write(name, s)


def _ask_if_too_long(node: Node) -> Node:
    """같은 콘티로 다시 그려도 넘치므로, 실패로 두지 않고 SHORTEN에서 관리자를 기다린다."""

    def run(s: State) -> Update:
        try:
            return {**node(s), "fit_error": ""}
        except DoesNotFitError as error:
            return {"fit_error": str(error)}

    return run


def shorten(s: State) -> Update:
    """SHORTEN. 고치면 H02의 edit_conti처럼 다시 쓰고 평가한 뒤 M01부터 만든다."""
    retries = s.get("video_retry", 0)
    round_ = s.get("review_round", 0)
    request_id = f"{s['run_id']}:SHORTEN:{round_}"
    answer = interrupt(
        {
            "stage": "SHORTEN",
            "node": "M03",
            "request_id": request_id,
            "reason": s["fit_error"],
            "selected_id": s["selected_id"],
            "can_retry": retries < MAX_VIDEO_RETRIES,
            "error": s.get("answer_error", ""),
        }
    )
    decisions = ("discard", *(("edit_conti",) if retries < MAX_VIDEO_RETRIES else ()))
    error = _answer_error(answer, request_id, decisions)
    if not error:
        if answer.get("role") != "ADMIN":
            error = "콘티를 정할 권한이 없습니다."
        elif not _filled(answer.get("feedback")):
            error = "무엇을 줄일지 필요합니다."
    if error:
        return {"answer_error": error}
    update: Update = {
        "answer_error": "",
        "fit_error": "",
        "decision": answer["decision"],
        "feedback": answer["feedback"],
        "answers": [_record("SHORTEN", s["selected_id"], answer)],
        "review_round": round_ + 1,
    }
    if answer["decision"] == "edit_conti":
        update |= {"video_retry": retries + 1, **_edit_selected(s)}
    return update


def _edit_selected(s: State) -> Update:
    """고른 콘티를 고치게 한다. 선정은 닫아 두고 다시 평가한 뒤 정한다."""
    # 앞서 상한을 넘어 물었던 표시가 남으면 고친 콘티를 평가한 뒤 또 묻게 된다
    action = "FINISH_ORDINARY" if s["phase"] == "GENERAL" else "REVISE_MASTER"
    return {"to_revise": [s["selected_id"]], "next_action": action, **_close_selection(s)}


def _can_clean(s: State) -> bool:
    # X01이 게시되지 않은 것을 확인해 FAILED로 바꾸기 전에는 지우지 않는다
    return s.get("cleanup_verified") is True and s.get("publication") == "FAILED"


def _record(
    stage: Literal["H00", "H01", "H02", "CONFIRM", "SHORTEN"], target: str, answer: Update
) -> HumanAnswer:
    return {
        "stage": stage,
        "target": target,
        "decision": answer["decision"],
        "answered_by": answer["reviewer_id"],
        "role": answer.get("role"),
        "answered_at": _now(),
        "feedback": answer.get("feedback", ""),
    }


def _answer_error(answer: object, request_id: str, decisions: tuple[str, ...]) -> str:
    # 늦게 온 답이나 두 번 보낸 답은 지금 기다리는 요청과 번호가 다르다
    if not isinstance(answer, dict) or answer.get("request_id") != request_id:
        return "지금 기다리는 요청에 대한 답이 아닙니다."
    if not _filled(answer.get("reviewer_id")):
        return "누가 답했는지 필요합니다."
    if answer.get("decision") not in decisions:
        return f"고를 수 있는 답이 아닙니다. 가능한 답: {', '.join(decisions)}"
    return ""


def _filled(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_sha256(value: object) -> bool:
    try:
        TypeAdapter(Sha256).validate_python(value, strict=True)
    except ValidationError:
        return False
    return True


def _future(value: object, margin: timedelta = timedelta()) -> str:
    """미래 시각을 UTC 초 단위로 맞춘다. 표기만 달라도 승인 해시가 바뀐다.

    margin보다 뒤가 아니면 빈 값.
    """
    try:
        time = datetime.fromisoformat(value) if isinstance(value, str) else None
        if time is None or time.tzinfo is None:
            return ""
        # 소수초를 버리면 이미 지난 시각이 될 수 있어 버린 뒤에 비교한다
        time = time.astimezone(UTC).replace(microsecond=0)
        return time.isoformat() if time > datetime.now(UTC) + margin else ""
    except (ValueError, OverflowError):
        return ""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _writer(s: State) -> str:
    return "P04" if s["phase"] == "GENERAL" else "P05"


def _after_select(s: State) -> str:
    if s["answer_error"]:
        return "H01"
    return {
        "select": "CHECK",
        "regenerate": "P04",
        "reevaluate": "E01",
        "reaggregate": "E02",
    }.get(s["decision"], END)


def _after_check(s: State) -> str:
    if not s["selected_id"]:
        return "E02"
    return "M01" if s["production"] == "PRODUCE" else END


def _after_review(s: State) -> str:
    if s["answer_error"]:
        return "H02"
    after = {"approve": "S01", "redo_video": "CHECK", "edit_conti": _writer(s)}
    return after.get(s["decision"], END)


def _after_shorten(s: State) -> str:
    if s["answer_error"]:
        return "SHORTEN"
    return _writer(s) if s["decision"] == "edit_conti" else END


def _after_booking(s: State) -> str:
    booked = s.get("buffer_post_id") and s.get("publication") != "UNKNOWN"
    return "V01" if booked else "X01"


def build_graph(
    nodes: Mapping[str, Node],
    *,
    judge: Judge,
    can_override: Callable[[State, str], bool],
    can_produce: Callable[[State], bool],
    reevaluated: Callable[[State], Mapping[str, Result]],
    check_adoption: Callable[[State], AdoptionCheck],
    save_adoption: Callable[[AdoptionTarget], None],
    checkpointer: BaseCheckpointSaver[Any],
) -> CompiledStateGraph[State, None, State, State]:
    """평가 기록을 봐야 하는 판단은 밖에서 받는다.

    judge: 평가 기록의 최종 판정. 평가 ID와 대상 버전이 다르면 예외를 낸다.
    can_override: 필수 조건, 사실, 공유에 문제가 없고 점수만 미달했는가.
    can_produce: 제작 직전에 버전, 평가자, 필수 조건, 공유 판정이 모두 맞는가.
    reevaluated: expected의 콘티마다 그 뒤에 다시 평가한 가장 최근 기록. 키는 새로 만든다.
        next_action이 WRITES_STORYBOARD면 끝나지 않은 평가 요청이 있을 때 RetryableError를 낸다.
    check_adoption: 가장 최근 평가, 공유, 파일 해시, 원문 비교를 읽어 판단만 한다. 아무것도 저장하지
        않는다. 비교가 없거나 불확실하면 ASK, 관리자도 승인할 수 없으면 BLOCK이다. answers의
        마지막 답이 지금 평가와 근거에 대한 H00 승인이면 ASK 대신 ADOPTED를 낸다. basis_sha256에는
        읽은 근거의 해시를 담는다. 넣는 값과 순서는 graph-design.md를 따르고 관리자의 답은 뺀다.
        basis에는 채택 기록에 적을 원문과 비교 기록의 참조를 담는다.
    save_adoption: 그래프의 대조까지 통과한 대상의 채택 기록을 저장한다. 저장하기 직전에 근거를 다시
        읽어 조건을 통과하는지, 평가 ID와 두 해시가 넘겨받은 값과 같은지 모두 확인한다. 하나라도
        다르면 저장하지 않고 RetryableError를 낸다. 이어서 실행하면 확인부터 다시 한다.
        관리자 승인이면 approval의 target을 채택 ID로, answered_at을 결정 시각으로 쓴다. 다시 불려도
        같은 기록이 하나만 남아야 한다. 관리자의 반려도 approval에 담아 넘긴다. 근거가 바뀌었어도
        관리자에게 물을 때의 basis로 저장하고, 저장하지 못했으면 예외를 낸다.
    """
    if nodes.keys() != set(NODES):
        raise ValueError(f"노드 구성이 다릅니다: {sorted(nodes.keys() ^ set(NODES))}")

    def evaluate(s: State) -> Update:
        update: Update = {}
        rows = [s["results"][key] for key in s["expected"] if key in s.get("results", {})]
        if len(rows) == len(s["expected"]) and all(
            row["verdict"] in ("SCORED", "HOLD") for row in rows
        ):
            # 평가를 기다리다 이어 왔거나 E01 뒤에 새 평가가 저장됐으면 그 결과로 집계한다.
            # next_action은 지난 회차의 값이라 넘기지 않는다
            before = {name: value for name, value in s.items() if name != "next_action"}
            if found := reevaluated(cast(State, before)):
                update = _select_again(s, found, close_selection=False)
                s = cast(State, {**s, **update, "results": {**s["results"], **found}})
        update |= aggregate(s, judge, can_override)
        if update["next_action"] in WRITES_STORYBOARD and reevaluated(
            cast(State, {**s, "next_action": update["next_action"]})
        ):
            raise RetryableError("집계하는 동안 새 평가가 저장됐습니다. 다시 집계합니다.")
        return update

    def check(s: State) -> Update:
        # 영상만 다시 만들 때는 이미 제작을 시작한 선정을 그대로 쓴다
        if s.get("decision") != "redo_video" and (found := reevaluated(s)):
            return _select_again(s, found)
        # 관리자가 고른 미달 콘티의 제작 허용은 미합의라 통과한 콘티만 넘긴다
        allowed = s["selected_id"] in s["eligible_ids"] and can_produce(s) is True
        return {"production": "PRODUCE" if allowed else "BLOCK"}

    graph = StateGraph(State)
    own: dict[str, OwnNode] = {
        "ADOPT": lambda s: adopt(s, check_adoption, save_adoption),
        "H00": check_til,
        "E02": evaluate,
        "H01": lambda s: select(s, can_override, reevaluated),
        "CHECK": check,
        "H02": review,
        "M03": _ask_if_too_long(nodes["M03"]),
        "SHORTEN": shorten,
        "LATER": wait_for_check,
        "B01": _unknown_if_manual(nodes["B01"]),
        "V01": _unknown_if_manual(nodes["V01"]),
        "CONFIRM": confirm,
        **{name: _confirm_if_manual(name, nodes[name]) for name in CONFIRM_IDS},
    }
    # LangGraph 타입은 인자 이름까지 state로 고정해 Callable을 받지 않는다
    every: dict[str, Any] = {**nodes, **own}
    for name, node in every.items():
        graph.add_node(name, node)
    for chain in (
        (START, "A01"),
        ("P01", "P02"),
        ("P04", "E01", "E02"),
        ("P05", "E01"),
        ("M01", "M02", "M03"),
        ("LATER", "V01"),
    ):
        for a, b in pairwise(chain):
            graph.add_edge(a, b)

    def branch(source: str, choose: Callable[[State], str], *targets: str) -> None:
        graph.add_conditional_edges(source, choose, list(targets))

    branch("A01", lambda s: "P01" if s["intake"] == "NEW" else END, "P01", END)
    branch(
        "P02",
        lambda s: "ADOPT" if s["til_status"] == "READY" and s.get("normalized_ref") else END,
        *("ADOPT", END),
    )
    after_adoption = {"ADOPTED": "P04", "ASK": "H00"}
    branch("ADOPT", lambda s: after_adoption.get(s["til_adoption"], END), "P04", "H00", END)
    after_evaluation = {
        "FINISH_ORDINARY": "P04",
        "REVISE_MASTER": "P05",
        "PRODUCTION_CHECK": "CHECK",
        "HUMAN_SELECT": "H01",
        "HUMAN_REVIEW_REQUIRED": "H01",
        "OVER_LIMIT": "H01",
        "EDIT_ON_HOLD": "H01",
        "NEW_MASTER": "P05",
        "CHECK_INPUT": END,
        "VERIFY_TIL": END,
    }
    branch(
        "E02",
        lambda s: after_evaluation[s["next_action"]],
        "P04",
        "P05",
        "CHECK",
        "H01",
        END,
    )
    branch("H01", _after_select, "H01", "CHECK", "P04", "E01", "E02", END)
    branch("CHECK", _after_check, "E02", "M01", END)
    branch("M03", lambda s: "SHORTEN" if s.get("fit_error") else "H02", "SHORTEN", "H02")
    branch("SHORTEN", _after_shorten, "SHORTEN", "P04", "P05", END)
    branch("H02", _after_review, "H02", "S01", "CHECK", "P04", "P05", END)
    for name, after in (("S01", ["S02"]), ("S02", ["B01", "H02"]), ("F01", [END]), ("C01", [END])):
        branch(name, partial(_after_write_or_confirm, name), "CONFIRM", *after)
    # 예약됐는지 모르면 다시 예약하지 않고 사람이 확인한다
    branch("B01", _after_booking, "V01", "X01")
    after_check = {"PUBLISHED": "F01", "PENDING": "LATER"}
    branch("V01", lambda s: after_check.get(s["publication"], "X01"), "F01", "LATER", "X01")
    branch("X01", lambda s: "C01" if _can_clean(s) else END, "C01", END)
    return graph.compile(checkpointer=checkpointer).with_config({"recursion_limit": MAX_STEPS})


def run_status(snapshot: StateSnapshot) -> RunStatus:
    """실행 기록에 남길 상태. 이름은 docs/storyboard/flow-nodes-state.md를 따른다."""
    s = snapshot.values
    if snapshot.interrupts:
        waiting: dict[str, RunStatus] = {
            "H00": "HELD",
            "H01": "PENDING_SELECT",
            "H02": "PENDING_APPROVAL",
            "CONFIRM": "MANUAL_REQUIRED",
            "SHORTEN": "MANUAL_REQUIRED",
            "V01": "SCHEDULED",
        }
        return waiting[snapshot.interrupts[0].value["stage"]]
    errors = [task.error for task in snapshot.tasks if task.error]
    if errors:
        # DB에서 다시 읽으면 예외가 아니라 repr 문자열로 온다
        manual = any("ManualRequiredError(" in f"{error!r}" for error in errors)
        return "MANUAL_REQUIRED" if manual else "FAILED"
    if snapshot.next:
        if s.get("approval_digest"):
            return "PUBLISHING"
        return "RENDERING" if snapshot.next[0] in ("M01", "M02", "M03", "H02") else "DRAFT"
    if s.get("publication") == "PUBLISHED":
        return "PUBLISHED"
    if s.get("approval_digest"):
        return "COMPENSATED" if _can_clean(cast(State, s)) else "MANUAL_REQUIRED"
    held = s.get("next_action") in ("CHECK_INPUT", "VERIFY_TIL") or s.get("til_status") == "HOLD"
    blocked = "BLOCK" in (s.get("til_adoption"), s.get("production"))
    return "HELD" if held or blocked else "DISCARDED"
