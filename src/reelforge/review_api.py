"""완성된 영상(H02)을 보고 승인하거나 반려하는 API."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import Field
from starlette.types import Receive, Scope, Send

from ports.notifier import Notifier

from .auth import Token, current_user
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
    """publish_at은 고정 ISO 시각 또는 전송 뒤 시각 결정을 승인하는 asap이다."""

    decision: Literal["approve", "discard", "redo_video", "edit_conti"]
    publish_at: Annotated[str | None, Field(max_length=40)] = None


class Preview(FileResponse):
    """검사한 복사본만 보내고 전송이 끊겨도 정리한다."""

    def __init__(self, path: Path, folder: TemporaryDirectory[str]) -> None:
        self.folder = folder
        super().__init__(
            path, media_type="video/mp4", headers={"Cache-Control": "private, no-store"}
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            extensions = dict(scope.get("extensions", {}))
            extensions.pop("http.response.pathsend", None)
            await super().__call__({**scope, "extensions": extensions}, receive, send)
        finally:
            self.folder.cleanup()


def review_router(build: Build, notifier: Notifier) -> APIRouter:
    waiting = Waiting("H02", "PENDING_APPROVAL", SHOWN, build, notifier)
    router = waiting.router("/reviews", current_user)

    def check_video(state: dict[str, Any], copy: Path | None = None) -> None:
        path = Path(state["preview_ref"])
        try:
            with path.open("rb") as file:
                digest = hashlib.sha256()
                if copy is None:
                    digest = hashlib.file_digest(file, "sha256")
                else:
                    with copy.open("wb") as output:
                        while chunk := file.read(1024 * 1024):
                            digest.update(chunk)
                            output.write(chunk)
                found = digest.hexdigest()
        except OSError:
            raise HTTPException(404, "영상 파일을 찾지 못했어요.") from None
        if found != state["preview_sha256"]:
            raise HTTPException(409, "영상 파일이 만든 뒤에 바뀌었어요.")

    @router.get("/{run_id}/video")
    def video(run_id: str, request_id: str, token: Token) -> FileResponse:
        _, state = waiting.asked(run_id, request_id)
        folder = TemporaryDirectory()
        try:
            copy = Path(folder.name) / "preview.mp4"
            check_video(state, copy)
            waiting.recheck(run_id, request_id, token)
            return Preview(copy, folder)
        except Exception:
            folder.cleanup()
            raise

    @router.post("/{run_id}")
    def answer(run_id: str, body: ReviewReply, token: Token) -> dict[str, Any]:
        check = check_video if body.decision == "approve" else None
        return waiting.answer(run_id, body, token, check=check)

    return router
