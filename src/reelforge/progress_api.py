"""진행 상황 조회 API. 팀원은 본인이 올린 노트를, 팀장은 모든 노트를 본다."""

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response

from adapters import progress, uploads
from adapters.users import User

from .auth import Token, current_admin, current_user, logged_in, recheck_admin
from .raw_topic import _shareable
from .schedule import next_run

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Overview:
    runs: list[progress.Progress]
    queued: list[progress.Queued]
    next_run_at: datetime | None  # 자동 실행을 켜지 않은 서버면 None


# 문구는 review_node.py가 정한다
_REVISED = "한 번 고침 · "
_SHARE_BLOCKED = "공유 제한으로 넘기지 않음"


@dataclass(frozen=True)
class Round:
    """판 하나의 평가에서 걸린 점."""

    key: str  # 문서ID@판
    findings: list[str]


@dataclass(frozen=True)
class Stop:
    node: str
    kind: Literal["TEMPORARY", "PERMANENT", "MANUAL", "UNKNOWN"]
    failed_at: datetime
    resumed_at: datetime | None


@dataclass(frozen=True)
class Diagnosis:
    run_status: str
    til_status: str | None
    adoption_blocked: bool
    blocked: bool  # 공유 차단. 참이면 걸린 점과 비교한 값을 주지 않는다
    # NONE 평가 기록 없음, PARTIAL 평가는 있는데 걸린 점 기록이 없음, MISMATCH 두 기록이 안 맞음
    record: Literal["OK", "NONE", "PARTIAL", "MISMATCH"]
    duplicate: bool  # 같은 판의 평가가 둘 이상이다
    evaluations: list[progress.Evaluation]
    rounds: list[Round]
    stops: list[Stop]


# 예외 종류의 이름만 보고 가른다. 원인은 여기서 알 수 없다
_KINDS: dict[str, Literal["TEMPORARY", "PERMANENT", "MANUAL"]] = {
    "RetryableError": "TEMPORARY",
    "FatalError": "PERMANENT",
    "ManualRequiredError": "MANUAL",
}


def _failed(lines: list[str]) -> list[str]:
    # 고칠 점의 번호(R1)는 화면에 없는 번호다
    passed = ("· 지지됨", "· 예", "새 오류 · 아니오")
    return [line for line in lines if not line.endswith(passed) and not line.startswith("고칠 점")]


def _failed_checks(log: list[str]) -> list[str]:
    """마지막 정제본에서 걸린 점만 남긴다."""
    revised = max((n for n, line in enumerate(log) if line.startswith(_REVISED)), default=-1)
    return _failed(log[revised + 1 :])


def _rounds(state: dict[str, Any], evaluations: list[progress.Evaluation]) -> list[Round] | None:
    """걸린 점을 판별로 나눈다. 평가 기록과 하나라도 어긋나면 None이다."""
    log: list[str] = state.get("review_log", [])
    marks = [n for n, line in enumerate(log) if line.startswith(_REVISED)]
    if len(marks) > 1:
        return None
    parts = [(state.get("draft_ref", ""), log[: marks[0]] if marks else log)]
    if marks:
        parts.append((log[marks[0]].removeprefix(_REVISED), log[marks[0] + 1 :]))
    ids = {f"{one.document_id}@{one.version}": one.evaluation_id for one in evaluations}
    if len(ids) != len(evaluations) or set(ids) != {key for key, _ in parts}:
        return None
    # 사실 항목은 "문서ID@판#번호 · 판정"이라 다른 판의 것이 섞였는지 보인다
    for key, lines in parts:
        if any("#" in line and not line.startswith(f"{key}#") for line in lines):
            return None
    final = parts[-1][0]
    if state.get("til_status") == "READY" and state.get("til_evaluation_id") != ids[final]:
        return None
    return [Round(key, _failed(lines)) for key, lines in parts]


def _still_shareable(state: dict[str, Any]) -> bool:
    """이 실행의 원문이 모두 지금도 쓸 수 있는가. 확인하지 못하면 아니라고 본다."""
    refs, topic_id = state.get("source_refs"), state.get("topic_id")
    if not isinstance(refs, list) or not refs or not isinstance(topic_id, str):
        return False
    try:
        for ref in refs:
            _shareable(ref, topic_id, uploads.find, uploads.latest_for_source)
    except Exception as error:  # 예외 문구에는 원문 참조가 들어 있어 종류만 남긴다
        logger.warning("원문 공유 상태를 확인하지 못함: %s", type(error).__name__)
        return False
    return True


def _judged(run_id: str) -> dict[str, Any]:
    try:
        return progress.judged(run_id)
    except Exception as error:  # 상세를 숨기고 평가 판정과 멈춘 기록은 보여 준다
        logger.warning("실행의 저장 상태를 읽지 못함: %s", type(error).__name__)
        return {}


def _diagnose(run_id: str, status: str) -> Diagnosis:
    found, blocked = progress.evaluations(run_id)
    state = _judged(run_id)
    log = state.get("review_log", [])
    # 보여 줄 상세가 없는 실행은 차단으로 표시하지 않는다
    blocked = blocked or _SHARE_BLOCKED in log or bool(found or log) and not _still_shareable(state)
    record: Literal["OK", "NONE", "PARTIAL", "MISMATCH"] = "OK"
    rounds: list[Round] = []
    if not found:
        record = "NONE"
    elif not log:
        record = "PARTIAL"
    else:
        matched = _rounds(state, found)
        if matched is None:
            record = "MISMATCH"
        else:
            rounds = matched
    duplicate = len({(one.document_id, one.version) for one in found}) < len(found)
    if blocked:
        rounds = []
        found = [
            replace(
                one,
                requests_resolved=None,
                facts_and_limits_preserved=None,
                new_errors=None,
                adopted=None,
            )
            for one in found
        ]
    stops = [
        Stop(one.node, _KINDS.get(one.error or "", "UNKNOWN"), one.failed_at, one.resumed_at)
        for one in progress.failures(run_id)
    ]
    return Diagnosis(
        run_status=status,
        til_status=state.get("til_status"),
        adoption_blocked=state.get("til_adoption") == "BLOCK",
        blocked=blocked,
        record=record,
        duplicate=duplicate,
        evaluations=found,
        rounds=rounds,
        stops=stops,
    )


def progress_router(*, scheduled: bool) -> APIRouter:
    router = APIRouter()

    @router.get("/progress")
    def show(
        user: Annotated[User, Depends(current_user)], response: Response, token: Token = None
    ) -> Overview:
        if not user.name:
            raise HTTPException(403, "이름을 먼저 정해 주세요.")
        admin = user.role == "ADMIN"
        owner = None if admin else user.user_id
        found = progress.runs(owner)
        if not admin:  # 오류의 종류는 실행을 복구하는 팀장만 쓴다
            found = [replace(one, error=None) for one in found]
        overview = Overview(found, progress.queued(owner), next_run() if scheduled else None)
        # 읽는 사이에 로그아웃했거나 역할이 바뀌었으면 주지 않는다
        if current_user(logged_in(token)).role != user.role:
            raise HTTPException(403, "역할이 바뀌었어요. 다시 불러와 주세요.")
        response.headers["Cache-Control"] = "no-store"
        return overview

    @router.get("/progress/{run_id}")
    def steps(
        run_id: str,
        user: Annotated[User, Depends(current_user)],
        response: Response,
        token: Token = None,
    ) -> list[progress.Step]:
        """실행 하나가 지나온 단계."""
        found = progress.steps(run_id, None if user.role == "ADMIN" else user.user_id)
        if current_user(logged_in(token)).role != user.role or not found:
            raise HTTPException(404, "볼 수 있는 실행이 없어요.")
        last = {one.node: n for n, one in enumerate(found) if one.status == "SUCCEEDED"}
        if "P02" in last:
            log, reason = progress.reasons(run_id)
            found[last["P02"]] = replace(found[last["P02"]], findings=_failed_checks(log))
            if "ADOPT" in last and reason:
                found[last["ADOPT"]] = replace(found[last["ADOPT"]], findings=[reason])
        response.headers["Cache-Control"] = "no-store"
        return found

    @router.get("/progress/{run_id}/diagnosis", dependencies=[Depends(current_admin)])
    def diagnosis(run_id: str, response: Response, token: Token = None) -> Diagnosis:
        """실행 하나의 판별 평가와 멈췄던 기록. 팀장만 본다."""
        status = progress.run_status(run_id)
        found = None if status is None else _diagnose(run_id, status)
        recheck_admin(token)
        if found is None:
            raise HTTPException(404, "볼 수 있는 실행이 없어요.")
        response.headers["Cache-Control"] = "no-store"
        return found

    return router
