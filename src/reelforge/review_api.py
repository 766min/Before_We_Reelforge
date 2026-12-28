"""완성된 영상(H02)을 보고 승인하거나 반려하는 API.

누가 무엇을 고를 수 있는지는 graph.review가 정한다. 여기서는 로그인한 사람을 채워 넘긴다.
"""

import hashlib
import logging
import traceback
from pathlib import Path
from threading import Thread
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot
from pydantic import BaseModel, Field

from adapters import run_views
from adapters.users import User
from ports.notifier import Notifier

from . import runs
from .auth import current_user
from .graph import run_status

logger = logging.getLogger(__name__)

# 답이 잘못됐으면 바로 끝나고, 다시 만들면 10분이 넘는다. 이만큼만 기다리고 나머지는 뒤에서 돈다
WAIT_SECONDS = 3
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


class Reply(BaseModel, extra="forbid"):
    # 화면이 보여 준 요청의 번호. 그사이 영상이 바뀌었으면 받지 않는다
    request_id: str
    decision: Literal["approve", "discard", "redo_video", "edit_conti"]
    feedback: Annotated[str, Field(max_length=2000)] = ""
    publish_at: Annotated[str | None, Field(max_length=40)] = None


def review_router(build: runs.Build, notifier: Notifier) -> APIRouter:
    """build와 notifier는 실행을 시작할 때 runs.start에 넣은 것과 같아야 한다."""
    router = APIRouter(prefix="/reviews", dependencies=[Depends(current_user)])

    def read(saver: BaseCheckpointSaver[Any], run_id: str) -> StateSnapshot:
        snapshot = build(saver).get_state({"configurable": {"thread_id": run_id}})
        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(404, "없는 작업이에요.")
        return snapshot

    def view(saver: BaseCheckpointSaver[Any], run_id: str) -> dict[str, Any]:
        # 먼저 보면 그사이 끝난 실행을 멈춘 것으로 보여 주지 않는다
        working = run_views.is_working(run_id)
        snapshot = read(saver, run_id)
        asked = _asked(snapshot)
        return {
            "run_id": run_id,
            "working": working,
            "status": run_status(snapshot),
            "request": asked and {name: asked[name] for name in SHOWN},
        }

    def resume(run_id: str, reply: dict[str, object]) -> None:
        try:
            runs.answer(run_id, reply, build, notifier)
        except Exception as error:
            # 예외 문구에는 비공개 자료가 섞일 수 있어 종류와 코드 위치만 남긴다
            where = "".join(traceback.format_tb(error.__traceback__))
            logger.error("영상 검수 뒤 멈춤: %s %s\n%s", run_id, type(error).__name__, where)

    @router.get("")
    def waiting() -> list[dict[str, Any]]:
        found = []
        with run_views.open_to_read() as saver:
            for run_id in run_views.with_status("PENDING_APPROVAL"):
                try:
                    found.append(view(saver, run_id))
                except HTTPException:  # 저장된 실행이 없는 기록 하나가 목록을 막지 않게 한다
                    logger.warning("목록에서 뺀 실행: %s", run_id)
        return found

    @router.get("/{run_id}")
    def one(run_id: str) -> dict[str, Any]:
        with run_views.open_to_read() as saver:
            return view(saver, run_id)

    @router.get("/{run_id}/video")
    def video(run_id: str, request_id: str) -> FileResponse:
        with run_views.open_to_read() as saver:
            snapshot = read(saver, run_id)
        _check(snapshot, request_id)
        path = Path(snapshot.values["preview_ref"])
        try:
            with path.open("rb") as file:
                found = hashlib.file_digest(file, "sha256").hexdigest()
        except OSError:
            raise HTTPException(404, "영상 파일을 찾지 못했어요.") from None
        if found != snapshot.values["preview_sha256"]:
            raise HTTPException(409, "영상 파일이 만든 뒤에 바뀌었어요.")
        headers = {"Cache-Control": "private, no-store"}
        return FileResponse(path, media_type="video/mp4", headers=headers)

    @router.post("/{run_id}")
    def answer(
        run_id: str, body: Reply, user: Annotated[User, Depends(current_user)]
    ) -> dict[str, Any]:
        """답을 넣고 지금 상태를 돌려준다. 200이어도 받아들여졌는지는 request로 확인해야 한다.

        같은 request_id가 그대로면 답을 받지 않은 것이고, 이유가 있으면 error에 있다.
        """
        with run_views.open_to_read() as saver:
            _check(read(saver, run_id), body.request_id)
        # 시각을 보내지 않았으면 빼야 정해 둔 시각을 쓴다
        reply = body.model_dump(exclude_none=True) | {
            "reviewer_id": user.user_id,
            "role": user.role,
        }
        # 데몬이 아니라서 서버를 끄면 외부에 쓰던 단계가 끝날 때까지 기다린다
        work = Thread(target=resume, args=(run_id, reply))
        work.start()
        work.join(WAIT_SECONDS)
        with run_views.open_to_read() as saver:
            found = view(saver, run_id)
            answers = read(saver, run_id).values.get("answers", [])
        # 두 사람이 함께 답하면 하나만 들어간다. 버려진 답을 처리하고 있다고 알리면 안 된다
        said = next((each for each in reversed(answers) if each["stage"] == "H02"), None)
        mine = said and (said["answered_by"], said["decision"]) == (user.user_id, body.decision)
        asked = found["request"]
        unchanged = asked and asked["request_id"] == body.request_id
        if not work.is_alive() and not mine and (found["working"] or not unchanged):
            raise HTTPException(409, "다른 사람이 먼저 답해서 이 답은 저장하지 않았어요.")
        return found

    return router


def _asked(snapshot: StateSnapshot) -> dict[str, Any] | None:
    asked = snapshot.interrupts[0].value if snapshot.interrupts else {}
    return asked if asked.get("stage") == "H02" else None


def _check(snapshot: StateSnapshot, request_id: str) -> None:
    asked = _asked(snapshot)
    if not asked or asked["request_id"] != request_id:
        raise HTTPException(409, "이미 처리했거나 내용이 바뀐 영상이에요. 다시 불러와 주세요.")
