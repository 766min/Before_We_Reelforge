"""수동 확인(CONFIRM)에서 기다리는 실행을 조회하고 관리자의 확인 결과로 재개하는 API."""

import re
from collections.abc import Callable, Mapping
from hashlib import sha256
from typing import Annotated, Any, Literal, cast

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot
from pydantic import BaseModel, Field, field_validator

from adapters import drive, run_views
from adapters.mcp_call import run as run_async
from common.exceptions import FatalError, ManualRequiredError
from ports.notifier import Notifier

from . import runs
from .auth import Token, current_admin, recheck_admin
from .graph import run_status
from .runs import Build
from .state import State

RunId = Annotated[str, Path(pattern=r"^[a-z0-9_-]+$")]
SHOWN = ("request_id", "node", "reason", "needs", "error")
_DRIVE_FILE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ConfirmReply(BaseModel, extra="forbid"):
    """관리자가 외부 작업 결과를 직접 확인한 뒤 보내는 응답."""

    request_id: Annotated[str, Field(min_length=1, pattern=r"^\S+$")]
    decision: Literal["done", "not_done"]
    feedback: Annotated[str, Field(min_length=1, max_length=2000)]
    drive_file_id: Annotated[str | None, Field(min_length=1, max_length=256, pattern=r"^\S+$")] = (
        None
    )
    notion_id: Annotated[str | None, Field(min_length=1, max_length=256, pattern=r"^\S+$")] = None

    @field_validator("feedback")
    @classmethod
    def _valid_feedback(cls, value: str) -> str:
        if "\x00" in value or not value.strip():
            raise ValueError("확인 내용을 적어 주세요.")
        return value

    @field_validator("request_id", "drive_file_id", "notion_id")
    @classmethod
    def _no_nul(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("잘못된 문자열입니다.")
        return value


def drive_video_sha256(file_id: str) -> str:
    """Drive에 올라간 MP4 영상의 메타데이터와 바이트를 직접 확인해 SHA-256 해시를 구한다."""
    if not _DRIVE_FILE_ID.fullmatch(file_id):
        raise FatalError("Drive 파일 ID 형식이 올바르지 않습니다.")

    async def inspect(api: httpx.AsyncClient) -> str:
        response = await drive._read(
            api,
            f"drive/v3/files/{file_id}",
            {"fields": "id,mimeType,trashed"} | drive._SHARED,
            "영상 확인",
            unknown=None,
        )
        try:
            meta = response.json()
        except ValueError:
            raise ManualRequiredError("Drive 영상 정보 형식이 예상과 다릅니다.") from None
        if (
            not isinstance(meta, dict)
            or meta.get("id") != file_id
            or meta.get("trashed") is not False
            or meta.get("mimeType") != "video/mp4"
        ):
            raise ManualRequiredError("Drive 파일이 유효한 MP4 영상이 아닙니다.")
        content = await drive._download_large(api, file_id, unknown=None)
        if not content:
            raise ManualRequiredError("Drive 영상 파일이 비어 있습니다.")
        return sha256(content).hexdigest()

    return run_async(drive.api, inspect)


def _read_committed(build: Build, saver: BaseCheckpointSaver[Any], run_id: str) -> StateSnapshot:
    graph = build(saver)
    latest = graph.get_state({"configurable": {"thread_id": run_id}})
    return graph.get_state(latest.config) if latest.values else latest


def _confirm_request(snapshot: StateSnapshot) -> dict[str, Any] | None:
    request = snapshot.interrupts[0].value if snapshot.interrupts else None
    if not isinstance(request, Mapping) or request.get("stage") != "CONFIRM":
        return None
    return {key: request[key] for key in SHOWN}


def _validate_external_ids(body: ConfirmReply, needs: object) -> None:
    if needs not in ("drive_file_id", "notion_id", ""):
        raise FatalError(f"지원하지 않는 확인 항목입니다: {needs}")
    if body.decision == "not_done":
        if body.drive_file_id is not None or body.notion_id is not None:
            raise HTTPException(422, "완료되지 않은 확인에는 외부 ID를 함께 보낼 수 없습니다.")
        return
    if needs == "drive_file_id":
        if body.drive_file_id is None or body.notion_id is not None:
            raise HTTPException(422, "Drive 파일 ID만 입력해야 합니다.")
    elif needs == "notion_id":
        if body.notion_id is None or body.drive_file_id is not None:
            raise HTTPException(422, "Notion 문서 ID만 입력해야 합니다.")
    else:
        if body.drive_file_id is not None or body.notion_id is not None:
            raise HTTPException(422, "이 확인에는 외부 ID를 입력할 수 없습니다.")


def confirm_router(
    build: Build,
    notifier: Notifier,
    *,
    read_drive_sha256: Callable[[str], str] | None = drive_video_sha256,
    confirm_cleanup: Callable[[State], None] | None = None,
) -> APIRouter:
    """CONFIRM 단계에 멈춘 실행 목록, 단건 상태, 관리자 확인 응답 라우터를 만든다."""
    router = APIRouter(prefix="/admin/confirmations", dependencies=[Depends(current_admin)])

    @router.get("")
    def list_confirmations(token: Token = None) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        run_ids = run_views.with_status("MANUAL_REQUIRED")
        with run_views.open_to_read() as saver:
            for run_id in run_ids:
                working = run_views.is_working(run_id)
                snapshot = _read_committed(build, saver, run_id)
                request = _confirm_request(snapshot)
                if request is None:
                    continue
                views.append(
                    {
                        "run_id": run_id,
                        "working": working,
                        "status": run_status(snapshot),
                        "request": request,
                    }
                )
        recheck_admin(token)
        return views

    @router.get("/{run_id}")
    def get_confirmation(run_id: RunId, token: Token = None) -> dict[str, Any]:
        working = run_views.is_working(run_id)
        with run_views.open_to_read() as saver:
            snapshot = _read_committed(build, saver, run_id)
        recheck_admin(token)
        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(404, "실행을 찾을 수 없습니다.")
        return {
            "run_id": run_id,
            "working": working,
            "status": run_status(snapshot),
            "request": _confirm_request(snapshot),
        }

    @router.post("/{run_id}")
    def reply_confirmation(
        run_id: RunId,
        body: ConfirmReply,
        admin_id: Annotated[str, Depends(current_admin)],
        token: Token = None,
    ) -> dict[str, Any]:
        with run_views.open_to_read() as saver:
            snapshot = _read_committed(build, saver, run_id)
        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(404, "실행을 찾을 수 없습니다.")
        request = _confirm_request(snapshot)
        if request is None or request["request_id"] != body.request_id:
            raise HTTPException(409, "지금 기다리는 확인 요청이 아닙니다.")

        node = request["node"]
        needs = request["needs"]
        _validate_external_ids(body, needs)

        reply: dict[str, object] = {
            "request_id": body.request_id,
            "decision": body.decision,
            "feedback": body.feedback,
            "reviewer_id": admin_id,
            "role": "ADMIN",
        }
        if body.decision == "done" and needs:
            reply[needs] = body.drive_file_id if needs == "drive_file_id" else body.notion_id

        if body.decision == "done" and node == "S01":
            if read_drive_sha256 is None:
                raise HTTPException(503, "Drive 파일 해시를 확인할 수 없습니다.")
            if body.drive_file_id is None:
                raise HTTPException(422, "Drive 파일 ID가 필요합니다.")
            digest = read_drive_sha256(body.drive_file_id)
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise ManualRequiredError("Drive 파일의 SHA-256 해시 형식이 올바르지 않습니다.")
            if digest != snapshot.values.get("preview_sha256"):
                raise HTTPException(409, "Drive 파일의 해시가 승인한 영상과 다릅니다.")
            reply["sha256"] = digest

        if body.decision == "done" and node == "C01" and confirm_cleanup is None:
            raise HTTPException(503, "영상 정리 결과를 확인할 수 없습니다.")

        def check() -> None:
            recheck_admin(token)
            if body.decision == "done" and node == "C01":
                assert confirm_cleanup is not None
                with run_views.open_to_read() as saver:
                    current = _read_committed(build, saver, run_id)
                try:
                    confirm_cleanup(cast(State, current.values))
                except ManualRequiredError as error:
                    raise HTTPException(409, str(error)) from None

        try:
            after = runs.answer(
                run_id,
                reply,
                build,
                notifier,
                expected_stage="CONFIRM",
                check=check,
            )
        except runs.StaleAnswerError:
            raise HTTPException(409, "지금 기다리는 확인 요청이 아닙니다.") from None
        except runs.RunNotFoundError:
            raise HTTPException(404, "실행을 찾을 수 없습니다.") from None

        return {
            "run_id": run_id,
            "run_status": run_status(after),
            "request": _confirm_request(after),
        }

    return router
