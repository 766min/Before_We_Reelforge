"""관리자가 기다리는 TIL 채택 요청에 답하는 API."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from ports.notifier import Notifier

from .auth import Token, current_admin, recheck_admin
from .graph import RunStatus, run_status
from .runs import Build, RunNotFoundError, StaleAnswerError, answer


class AdoptionReply(BaseModel, extra="forbid"):
    request_id: Annotated[str, Field(min_length=1, pattern=r"^\S+$")]
    decision: Literal["approve", "reject"]
    feedback: Annotated[str, Field(max_length=2000)] = ""

    @field_validator("feedback")
    @classmethod
    def reject_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("NUL 문자는 사용할 수 없습니다.")
        return value


def adoption_router(build: Build, notifier: Notifier) -> APIRouter:
    """같은 실행 잠금에서 H00과 요청 번호를 확인한 뒤에만 재개한다."""
    router = APIRouter(prefix="/admin/til-adoptions")

    @router.post("/{run_id}")
    def decide(
        run_id: Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")],
        body: AdoptionReply,
        admin_id: Annotated[str, Depends(current_admin)],
        token: Token = None,
    ) -> dict[str, RunStatus]:
        if body.decision == "reject" and not body.feedback.strip():
            raise HTTPException(422, "반려 이유가 필요합니다.")
        try:
            snapshot = answer(
                run_id,
                {
                    "request_id": body.request_id,
                    "decision": body.decision,
                    "feedback": body.feedback,
                    "reviewer_id": admin_id,
                    "role": "ADMIN",
                },
                build,
                notifier,
                expected_stage="H00",
                check=lambda: recheck_admin(token),
            )
        except StaleAnswerError:
            raise HTTPException(409, "지금 기다리는 요청이 아닙니다.") from None
        except RunNotFoundError:
            raise HTTPException(404, "실행을 찾을 수 없습니다.") from None
        return {"run_status": run_status(snapshot)}

    return router
