"""진행 상황 조회 API. 팀원은 본인이 올린 노트를, 팀장은 모든 노트를 본다."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response

from adapters import progress
from adapters.users import User

from .auth import Token, current_user, logged_in
from .schedule import next_run


@dataclass(frozen=True)
class Overview:
    runs: list[progress.Progress]
    queued: list[progress.Queued]
    next_run_at: datetime | None  # 자동 실행을 켜지 않은 서버면 None


def _failed_checks(log: list[str]) -> list[str]:
    """마지막 정제본에서 걸린 점만 남긴다. 문구는 review_node.py가 정한다."""
    revised = max((n for n, line in enumerate(log) if line.startswith("한 번 고침")), default=-1)
    # 고칠 점의 번호(R1)는 화면에 없는 번호다
    passed = ("· 지지됨", "· 예", "새 오류 · 아니오")
    return [
        line
        for line in log[revised + 1 :]
        if not line.endswith(passed) and not line.startswith("고칠 점")
    ]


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

    return router
