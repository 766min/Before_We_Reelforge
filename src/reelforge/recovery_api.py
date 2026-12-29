"""멈춘 실행의 읽기 전용 진단과 X01 이후 게시 확인 재개를 제공하는 관리자 API."""

import logging
from collections.abc import Sequence
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Path
from langchain_core.runnables import RunnableConfig
from langgraph.types import StateSnapshot
from pydantic import BaseModel, Field, field_validator

from adapters import resources, run_records, videos
from adapters.checkpoint import open_run
from adapters.persona_records import check_personas
from common.exceptions import FatalError, ManualRequiredError
from common.notifications import notify
from ports.notifier import Notifier
from ports.publisher import Publisher
from ports.records import RecordStore
from storyboard.generate import PERSONAS

from . import runs
from .auth import Token, current_admin, recheck_admin
from .graph import run_status
from .publication_nodes import _approved_request, _approved_video, read_booking
from .recovery import _cancelled_sync_matches, _saved_publication_card, inspect_saved_run
from .runs import Build
from .state import State
from .storyboard_node import MASTER

logger = logging.getLogger(__name__)

RunId = Annotated[str, Path(pattern=r"^[a-z0-9_-]+$")]
_VERIFY_NODE = "RECOVERY:VERIFY_POST"
# 체크포인트에 남은 오류 문자열 전체와 대조한다. 여기 없는 FatalError는 다시 돌리지 않는다
_NO_PERSONA = "FatalError('Personas에서 정확한 페르소나 판본을 찾지 못했습니다: "
_TOO_LONG = "FatalError('콘티의 글이 길어 화면에 다 들어가지 않습니다. 콘티를 줄여야 합니다.')"


class VerifyPublicationReply(BaseModel, extra="forbid"):
    """관리자가 X01 이후 완료된 Buffer 예약을 확인하고 V01로 재개할 때 보내는 요청."""

    feedback: Annotated[str, Field(min_length=1, max_length=2000)]

    @field_validator("feedback")
    @classmethod
    def _valid_feedback(cls, value: str) -> str:
        if "\x00" in value or not value.strip():
            raise ValueError("확인 내용을 적어 주세요.")
        return value


class ResumeReply(BaseModel, extra="forbid"):
    """원인을 없앤 실행을 이어 갈 때 보내는 요청. stage와 target은 GET으로 확인한 값이다."""

    stage: Literal["P04", "P05", "M03"]
    target: Annotated[str, Field(min_length=1, max_length=200)]
    feedback: Annotated[str, Field(min_length=1, max_length=2000)]


class ShortenReply(BaseModel, extra="forbid"):
    """SHORTEN에서 기다리는 실행의 콘티를 고치거나 폐기한다."""

    request_id: Annotated[str, Field(min_length=1, max_length=200)]
    decision: Literal["edit_conti", "discard"]
    feedback: Annotated[str, Field(min_length=1, max_length=2000)]


def _resumable(snapshot: StateSnapshot) -> tuple[str, str, str] | None:
    """좁게 허용한 두 오류로 멈춘 실행의 (단계, 대상, 저장된 오류). 아니면 None."""
    errors = [str(task.error) for task in snapshot.tasks if task.error]
    if snapshot.interrupts or len(snapshot.next) != 1 or len(errors) != 1:
        return None
    stage, error = snapshot.next[0], errors[0]
    if stage in ("P04", "P05") and error.startswith(_NO_PERSONA) and error.endswith("')"):
        return stage, error.removeprefix(_NO_PERSONA).removesuffix("')"), error
    if stage == "M03" and error == _TOO_LONG:
        row = snapshot.values["results"][snapshot.values["selected_id"]]
        return stage, f"{row['candidate_id']}@{row['revision']}", error
    return None


def _unready_personas(records: RecordStore | None, speakers: Sequence[str]) -> list[str]:
    if records is None:
        raise HTTPException(503, "페르소나 등록을 확인할 수 없습니다.")
    return [
        f"{found.speaker_id}@{found.version}"
        for found in check_personas(records, speakers)
        if not found.hash_matches
    ]


def recovery_router(
    build: Build,
    notifier: Notifier,
    *,
    publisher: Publisher | None = None,
    records: RecordStore | None = None,
) -> APIRouter:
    """실행 복구 진단 조회, X01 이후 V01 재개, 원인을 없앤 P04·P05·M03 재개 라우터를 만든다."""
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

    def saved(run_id: str) -> StateSnapshot:
        with open_run(run_id) as saver:
            try:
                return runs._saved(build(saver), {"configurable": {"thread_id": run_id}}, run_id)
            except runs.RunNotFoundError:
                raise HTTPException(404, "실행을 찾을 수 없습니다.") from None

    @router.get("/{run_id}/resume")
    def get_resume(run_id: RunId, token: Token = None) -> dict[str, Any]:
        snapshot = saved(run_id)
        recheck_admin(token)
        found = _resumable(snapshot)
        waiting = snapshot.interrupts[0].value if snapshot.interrupts else {}
        return {
            "run_id": run_id,
            "stage": found[0] if found else None,
            "target": found[1] if found else None,
            "shorten": waiting if waiting.get("stage") == "SHORTEN" else None,
        }

    @router.post("/{run_id}/resume")
    def resume(
        run_id: RunId,
        body: ResumeReply,
        admin_id: Annotated[str, Depends(current_admin)],
        token: Token = None,
    ) -> dict[str, Any]:
        # M03을 포함한 모든 재개 요청의 결과를 남긴다. 사유와 오류 문구는 비밀값이 섞일 수 있어 뺀다
        def audit(result: str) -> None:
            logger.info("실행 재개: %s %s 관리자 %s 결과 %s", run_id, body.stage, admin_id, result)

        try:
            found = _resumable(saved(run_id))
            refused = HTTPException(409, "이 요청으로 이어 갈 수 있는 상태가 아닙니다.")
            if found is None or found[:2] != (body.stage, body.target):
                raise refused

            def check(snapshot: StateSnapshot) -> None:
                recheck_admin(token)
                # 잠근 뒤에 다시 본다. 그사이 이어 갔거나 다른 오류로 멈췄으면 돌리지 않는다
                if _resumable(snapshot) != found:
                    raise refused
                if body.stage == "M03":
                    return
                # 오류에는 한 화자만 남으므로 이 단계의 화자를 모두 확인한다
                general = [name for name in PERSONAS if name not in MASTER]
                speakers = MASTER if body.stage == "P05" else general
                if missing := _unready_personas(records, speakers):
                    raise HTTPException(409, f"등록을 확인하지 못한 페르소나: {', '.join(missing)}")

            after = runs.proceed(run_id, build, notifier, check=check, fixed=found[2])
        except HTTPException as error:
            audit(f"거절 {error.status_code}")
            raise
        except Exception as error:
            audit(f"실패 {type(error).__name__}")
            raise
        status = run_status(after)
        audit(status)
        return {"run_id": run_id, "run_status": status}

    @router.post("/{run_id}/shorten")
    def shorten_storyboard(
        run_id: RunId,
        body: ShortenReply,
        admin_id: Annotated[str, Depends(current_admin)],
        token: Token = None,
    ) -> dict[str, Any]:
        reply = {**body.model_dump(), "reviewer_id": admin_id, "role": "ADMIN"}
        try:
            after = runs.answer(
                run_id,
                reply,
                build,
                notifier,
                expected_stage="SHORTEN",
                check=lambda: recheck_admin(token),
            )
        except runs.StaleAnswerError:
            raise HTTPException(409, "지금 기다리는 요청이 아닙니다.") from None
        except runs.RunNotFoundError:
            raise HTTPException(404, "실행을 찾을 수 없습니다.") from None
        return {"run_id": run_id, "run_status": run_status(after)}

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
