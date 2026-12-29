"""관리자가 기다리는 TIL 채택 요청에 답하는 API."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import asynccontextmanager
from typing import Annotated, Literal, NotRequired, TypedDict

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from common.exceptions import ManualRequiredError
from ports.notifier import Notifier

from . import waiting
from .auth import Token, current_admin, recheck_admin
from .graph import RunStatus, run_status
from .runs import Build, RunNotFoundError, StaleAnswerError, answer

logger = logging.getLogger(__name__)


class AdoptionResult(TypedDict):
    run_status: RunStatus
    adoption_saved: NotRequired[Literal[True]]
    working: NotRequired[bool]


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

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, ThreadPoolExecutor]]:
        workers = ThreadPoolExecutor(thread_name_prefix="til-adoption")
        try:
            yield {"adoption_workers": workers}
        finally:
            await asyncio.to_thread(workers.shutdown)

    router = APIRouter(prefix="/admin/til-adoptions", lifespan=lifespan)

    @router.post("/{run_id}")
    def decide(
        request: Request,
        run_id: Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")],
        body: AdoptionReply,
        admin_id: Annotated[str, Depends(current_admin)],
        token: Token = None,
    ) -> AdoptionResult:
        if body.decision == "reject" and not body.feedback.strip():
            raise HTTPException(422, "반려 이유가 필요합니다.")
        adopted: Future[AdoptionResult] = Future()

        saved = False
        notices: list[Callable[[], None]] = []

        def acknowledge(started: bool) -> None:
            nonlocal saved
            saved = True
            if not started:
                return
            adopted.set_result({"run_status": "DRAFT", "adoption_saved": True, "working": True})

        def resume() -> AdoptionResult:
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
                on_adopted=acknowledge,
                defer_notice=notices.append,
            )
            return {"run_status": run_status(snapshot)}

        def execute() -> AdoptionResult:
            try:
                return resume()
            except Exception as error:
                if not saved:
                    raise
                # 이미 채택된 뒤 제작이 실패했다. 같은 승인을 다시 보내지 않도록 구분한다.
                logger.error("채택 후 제작 중 오류: %s", type(error).__name__)
                return {
                    "run_status": "MANUAL_REQUIRED"
                    if isinstance(error, ManualRequiredError)
                    else "FAILED",
                    "adoption_saved": True,
                    "working": False,
                }

        work: Future[AdoptionResult] = Future()

        def run_and_notify() -> None:
            # 알림 재시도 중에도 이미 멈춘 제작을 진행 중으로 보이지 않게 한다.
            try:
                work.set_result(execute())
            except BaseException as error:
                work.set_exception(error)
            for send in notices:
                send()

        try:
            # lifespan 없이 호출하는 환경에서는 종료까지 관리할 작업자가 없어 동기 처리한다.
            workers: ThreadPoolExecutor | None = getattr(request.state, "adoption_workers", None)
            if workers is None:
                run_and_notify()
                return work.result()
            workers.submit(run_and_notify)
            # 빨리 끝나면 기존 최종 상태를 그대로 돌려준다. 시간 경과만으로는 성공이 아니다.
            wait([work], timeout=waiting.WAIT_SECONDS)
            wait([work, adopted], return_when=FIRST_COMPLETED)
            if work.done():
                return work.result()
            return adopted.result()
        except StaleAnswerError:
            raise HTTPException(409, "지금 기다리는 요청이 아닙니다.") from None
        except RunNotFoundError:
            raise HTTPException(404, "실행을 찾을 수 없습니다.") from None

    return router
