"""멈춘 실행의 읽기 전용 진단과 X01 이후 게시 확인 재개를 제공하는 관리자 API."""

from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Path
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field, field_validator

from adapters import resources, run_records, videos
from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError
from common.notifications import notify
from ports.notifier import Notifier
from ports.publisher import Publisher

from . import runs
from .auth import Token, current_admin, recheck_admin
from .graph import run_status
from .publication_nodes import _approved_request, _approved_video, read_booking
from .recovery import _cancelled_sync_matches, _saved_publication_card, inspect_saved_run
from .runs import Build
from .state import State

RunId = Annotated[str, Path(pattern=r"^[a-z0-9_-]+$")]
_VERIFY_NODE = "RECOVERY:VERIFY_POST"


class VerifyPublicationReply(BaseModel, extra="forbid"):
    """관리자가 X01 이후 완료된 Buffer 예약을 확인하고 V01로 재개할 때 보내는 요청."""

    feedback: Annotated[str, Field(min_length=1, max_length=2000)]

    @field_validator("feedback")
    @classmethod
    def _valid_feedback(cls, value: str) -> str:
        if "\x00" in value or not value.strip():
            raise ValueError("확인 내용을 적어 주세요.")
        return value


def recovery_router(
    build: Build,
    notifier: Notifier,
    *,
    publisher: Publisher | None = None,
) -> APIRouter:
    """실행 복구 진단 조회와 X01 이후 V01 재개 라우터를 만든다."""
    router = APIRouter(prefix="/admin/recovery", dependencies=[Depends(current_admin)])

    @router.get("/{run_id}")
    def get_recovery(run_id: RunId, token: Token = None) -> dict[str, Any]:
        try:
            plan = inspect_saved_run(run_id, build, publisher=publisher)
        except FatalError as error:
            if "체크포인트가 없습니다" in str(error):
                raise HTTPException(404, "실행을 찾을 수 없습니다.") from None
            raise
        recheck_admin(token)
        post = (
            None
            if plan.post is None
            else {
                "status": plan.post.status,
                "published_at": (
                    plan.post.published_at.isoformat() if plan.post.published_at else None
                ),
                "url": plan.post.url,
            }
        )
        return {
            "run_id": run_id,
            "action": plan.action,
            "stage": plan.stage,
            "reason": plan.reason,
            "last_event": plan.last_event,
            "retention_event": plan.retention_event,
            "post": post,
        }

    @router.post("/{run_id}/verify-publication")
    def verify_publication(
        run_id: RunId,
        body: VerifyPublicationReply,
        token: Token = None,
        admin_id: Annotated[str, Depends(current_admin)] = "",
    ) -> dict[str, Any]:
        if publisher is None:
            raise HTTPException(503, "게시 결과를 확인할 수 없습니다.")
        _ = body.feedback
        notice = None
        try:
            with open_run(run_id) as saver:
                graph = build(saver)
                config: RunnableConfig = {"configurable": {"thread_id": run_id}}
                try:
                    snapshot = runs._saved(graph, config, run_id)
                except runs.RunNotFoundError:
                    raise HTTPException(404, "실행을 찾을 수 없습니다.") from None
                recheck_admin(token)
                if (
                    snapshot.next
                    or snapshot.interrupts
                    or run_status(snapshot) != "MANUAL_REQUIRED"
                ):
                    raise HTTPException(409, "게시 결과를 다시 확인할 수 있는 상태가 아닙니다.")
                state = cast(State, snapshot.values)
                try:
                    request, approval = _approved_request(state)
                    _approved_video(state, request, approval)
                    booking = read_booking(state)
                except (FatalError, ManualRequiredError) as error:
                    raise HTTPException(409, str(error)) from None
                if (
                    booking is None
                    or not booking.operation_key.startswith("buffer:")
                    or booking.status != "DONE"
                    or booking.in_progress
                    or not booking.external_id
                    or booking.content_hash != request.digest()
                ):
                    raise HTTPException(409, "완료된 Buffer 예약 작업 근거를 확인할 수 없습니다.")
                post_id = booking.external_id
                if state.get("buffer_post_id") not in (None, "", post_id):
                    raise HTTPException(409, "저장된 게시물 ID와 예약 작업의 ID가 다릅니다.")
                entry = videos.publication(run_id)
                if (
                    entry is None
                    or entry.approval_digest != request.digest()
                    or entry.buffer_post_id not in (None, post_id)
                ):
                    raise HTTPException(
                        409, "현재 승인과 일치하는 게시 원장 기록을 확인할 수 없습니다."
                    )
                try:
                    post = publisher.result(post_id)
                except ManualRequiredError as error:
                    raise HTTPException(409, str(error)) from None
                if post.status not in ("SCHEDULED", "PUBLISHED", "CANCELLED"):
                    raise HTTPException(
                        409, "Buffer 게시물 상태가 예약, 게시 완료 또는 취소 상태가 아닙니다."
                    )
                cancelled = entry.status == "CANCELLED" or state.get("publication") == "CANCELLED"
                if cancelled and post.status == "SCHEDULED":
                    raise HTTPException(409, "취소된 예약은 다시 예약 상태로 되돌릴 수 없습니다.")
                if post.status == "CANCELLED":
                    if entry.status == "PUBLISHED":
                        raise HTTPException(
                            409, "이미 게시 완료된 기록은 취소 상태로 되돌릴 수 없습니다."
                        )
                    if not state.get("notion_id"):
                        raise HTTPException(
                            409,
                            "동기화할 Notion 게시 카드가 없어 취소 상태를 다시 실행할 수 없습니다.",
                        )
                    sync = resources.read(
                        resources.operation_key(
                            "notion",
                            "publication_cancelled",
                            request.video_id,
                            request.video_version,
                        )
                    )
                    if sync is not None:
                        if sync.status == "DONE":
                            card = _saved_publication_card(state)
                            if _cancelled_sync_matches(state, sync, card, post_id=post_id):
                                raise HTTPException(
                                    409, "이미 Notion 취소 상태 동기화가 완료됐습니다."
                                )
                            raise HTTPException(
                                409,
                                "Notion 취소 상태 작업 기록이 현재 카드와 다릅니다. "
                                "수동으로 확인해야 합니다.",
                            )
                        if sync.status == "UNKNOWN":
                            raise HTTPException(
                                409, "이전 Notion 취소 상태 반영 결과를 수동으로 확인해야 합니다."
                            )
                        if sync.in_progress:
                            raise HTTPException(
                                409, "Notion 취소 상태 동기화가 이미 진행 중입니다."
                            )
                recheck_admin(token)
                if post.status == "CANCELLED":
                    if entry.status != "CANCELLED" or entry.buffer_post_id is None:
                        videos.save_publication(request, "CANCELLED", buffer_post_id=post_id)
                    next_publication: Literal["PENDING", "CANCELLED"] = "CANCELLED"
                else:
                    if entry.buffer_post_id is None:
                        if cancelled:
                            next_status: videos.Status = "CANCELLED"
                        elif entry.status == "PUBLISHED":
                            next_status = "PUBLISHED"
                        else:
                            next_status = "SCHEDULED"
                        videos.save_publication(request, next_status, buffer_post_id=post_id)
                    next_publication = "PENDING"
                run_records.start_verification(
                    run_id, admin_id, request.digest(), booking.operation_key, post_id
                )
                try:
                    graph.update_state(
                        config,
                        {
                            "buffer_post_id": post_id,
                            "publication": next_publication,
                            "publication_error": "",
                        },
                        as_node="B01",
                    )
                    run_records.finished(run_id, _VERIFY_NODE, "SUCCEEDED")
                except Exception as error:
                    run_records.finished(run_id, _VERIFY_NODE, "FAILED", error=type(error).__name__)
                    raise
                try:
                    after = runs._run(graph, config, None, notifier)
                finally:
                    notice = runs._stopped(graph, config, run_id)
        finally:
            if notice:
                notify(notifier, run_id, notice.alert, notice.details)

        return {
            "run_id": run_id,
            "run_status": run_status(after),
            "publication": after.values.get("publication"),
            "buffer_post_id": after.values.get("buffer_post_id"),
        }

    return router
