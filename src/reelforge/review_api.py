"""완성된 영상(H02)을 보고 승인하거나 반려하는 API."""

import hashlib
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import Field

from adapters.users import User
from ports.notifier import Notifier

from .auth import current_user
from .runs import Build
from .waiting import Reply, Waiting

# preview_ref는 서버 안의 파일 위치라 내보내지 않는다
SHOWN = (
    "request_id",
    "qc",
    "score_change",
    "caption",
    "channel_id",
    "publish_at",
    "publish_at_passed",
    "can_retry",
    "error",
)


class ReviewReply(Reply):
    decision: Literal["approve", "discard", "redo_video", "edit_conti"]
    publish_at: Annotated[str | None, Field(max_length=40)] = None


def review_router(build: Build, notifier: Notifier) -> APIRouter:
    waiting = Waiting("H02", "PENDING_APPROVAL", SHOWN, build, notifier)
    router = waiting.router("/reviews", current_user)

    @router.get("/{run_id}/video")
    def video(run_id: str, request_id: str) -> FileResponse:
        _, state = waiting.asked(run_id, request_id)
        path = Path(state["preview_ref"])
        try:
            with path.open("rb") as file:
                found = hashlib.file_digest(file, "sha256").hexdigest()
        except OSError:
            raise HTTPException(404, "영상 파일을 찾지 못했어요.") from None
        if found != state["preview_sha256"]:
            raise HTTPException(409, "영상 파일이 만든 뒤에 바뀌었어요.")
        headers = {"Cache-Control": "private, no-store"}
        return FileResponse(path, media_type="video/mp4", headers=headers)

    @router.post("/{run_id}")
    def answer(
        run_id: str, body: ReviewReply, user: Annotated[User, Depends(current_user)]
    ) -> dict[str, Any]:
        return waiting.answer(run_id, body, user)

    return router
