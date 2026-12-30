"""TIL 올리기 API. 받을 수 있는 파일인지 확인하고 UploadService의 파일별 결과를 돌려준다."""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from adapters import learning_topics, uploads
from adapters.uploads import NewFile, Original, Result
from adapters.users import User
from common.config import require
from ports.files import FileStore, Sharing

from . import upload_history
from .auth import current_user
from .upload_service import UploadService

# 임시값. 한 번에 받는 양은 팀에서 아직 정하지 않았다
MAX_FILES = 20
MAX_BYTES = 1_000_000
MAX_BODY = MAX_FILES * MAX_BYTES + 1_000_000  # 파일 이름과 다른 칸의 몫을 더한다
# 남의 원문과 겹쳤을 수도 있어, 어느 쪽과 겹쳤는지 알리지 않는다
CONFLICT = (
    "앞서 보낸 업로드와 내용이 다르거나 이미 다른 원문으로 등록한 파일이에요."
    " 파일과 고칠 원문을 확인하고 새로 올려 주세요."
)
_SOURCE_ID = re.compile(r"S[0-9]{2,}")


async def limit_body(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """본문을 받아 임시 파일로 쓰기 전에 거른다. 크기를 미리 알 수 없는 요청도 받지 않는다."""
    size = request.headers.get("content-length")
    if "transfer-encoding" in request.headers or (size is None and request.url.path == "/uploads"):
        return JSONResponse({"detail": "크기를 알 수 없는 요청은 받지 않아요."}, 411)
    if int(size or 0) > MAX_BODY:
        return JSONResponse({"detail": "한 번에 올리는 파일이 너무 커요."}, 413)
    return await call_next(request)


@dataclass(frozen=True)
class UploadResult(Result):
    sharing: Sharing | None
    uploader_confirmed: bool


def upload_router(files: FileStore) -> APIRouter:
    """files: 원문을 저장할 곳. 폴더는 DRIVE_TIL_RAW_FOLDER_ID에 적은, 사람이 미리 만든 폴더다."""
    router = APIRouter()
    router.include_router(upload_history.router)

    @router.get("/uploads/topics")
    def topics(
        user: Annotated[User, Depends(current_user)],
        response: Response,
    ) -> list[learning_topics.Topic]:
        """등록된 대주제 목록. 대주제는 공개 메타데이터다."""
        if not user.name:
            raise HTTPException(403, "이름을 먼저 정해 주세요.")
        response.headers["Cache-Control"] = "no-store"
        return learning_topics.list_topics()

    @router.post("/uploads/originals/{source_id}/topic", dependencies=[Depends(_check_raw_topic)])
    def assign_topic(
        source_id: str,
        user: Annotated[User, Depends(current_user)],
        response: Response,
        topic_id: Annotated[str, Form()],
    ) -> dict[str, str]:
        """기존 원문의 모든 판본에 등록된 대주제를 연결하거나 바꾼다."""
        if not user.name:
            raise HTTPException(403, "이름을 먼저 정해 주세요.")
        if not _SOURCE_ID.fullmatch(source_id):
            raise HTTPException(422, "원문 번호를 확인해 주세요.")
        cleaned = topic_id.strip()
        if not cleaned or "\x00" in topic_id:
            raise HTTPException(422, "등록된 대주제를 확인해 주세요.")
        try:
            uploads.assign_topic(user.user_id, source_id, cleaned, is_admin=user.role == "ADMIN")
        except (uploads.SourceNotFound, learning_topics.TopicNotFound) as error:
            raise HTTPException(404, str(error)) from None
        except learning_topics.InvalidTopic as error:
            raise HTTPException(422, str(error)) from None
        response.headers["Cache-Control"] = "no-store"
        return {"topic_id": cleaned}

    @router.get("/uploads/originals")
    def originals(
        user: Annotated[User, Depends(current_user)],
        response: Response,
    ) -> list[Original]:
        """고친 원문을 올릴 때 고를 본인 원문 목록. 이름과 판본은 가장 최근 판본 기준이다."""
        if not user.name:
            raise HTTPException(403, "이름을 먼저 정해 주세요.")
        response.headers["Cache-Control"] = "no-store"
        return uploads.originals(user.user_id)

    @router.post("/uploads", dependencies=[Depends(_check_raw_form)])
    def upload(
        user: Annotated[User, Depends(current_user)],
        upload_id: Annotated[UUID, Form()],
        sharing: Annotated[Sharing, Form()],
        file: list[UploadFile],
        revises: Annotated[str | None, Form()] = None,
        topics: Annotated[str | None, Form()] = None,
    ) -> list[UploadResult]:
        """답을 못 받았으면 같은 upload_id와 파일로 다시 보낸다. 두 번 저장하지 않는다.

        sharing은 올리는 사람이 직접 확인했을 때만 ALLOWED나 FORBIDDEN이다.
        revises를 주면 본인이 올린 원문의 새 판본으로 잇고, 없으면 topics가 필수다.
        """
        if not user.name:  # 정제본에 작성자로 들어간다. 화면도 이름을 먼저 묻는다
            raise HTTPException(403, "이름을 먼저 정해 주세요.")
        if revises is not None:
            if topics is not None:
                raise HTTPException(422, "수정판은 원문의 대주제를 이어받습니다.")
            if not _SOURCE_ID.fullmatch(revises):
                raise HTTPException(422, "고칠 원문 번호를 확인해 주세요.")
            if len(file) != 1:
                raise HTTPException(422, "고친 원문은 한 번에 파일 하나만 올릴 수 있어요.")
            if not any(one.source_id == revises for one in uploads.originals(user.user_id)):
                raise HTTPException(
                    404, "고칠 원문을 찾을 수 없어요. 본인이 올린 원문만 고칠 수 있어요."
                )
        # 설정이 없거나 받을 수 없는 파일이 있으면 하나도 등록하지 않는다
        folder_id = require("DRIVE_TIL_RAW_FOLDER_ID")
        if len(file) > MAX_FILES:
            raise HTTPException(413, f"한 번에 {MAX_FILES}개까지 올릴 수 있어요.")
        choices = _parse_topics(topics, revises, len(file))
        # Drive 함수가 비동기 코드를 따로 돌려서 이 함수와 파일 읽기는 동기로 둔다
        received = [
            NewFile(
                one.filename or "",
                one.file.read(MAX_BYTES + 1),
                sharing,
                revises=revises,
                **choice,
            )
            for one, choice in zip(file, choices, strict=True)
        ]
        for one in received:
            _check(one)

        try:
            outcome = UploadService(files, folder_id).upload(str(upload_id), user.user_id, received)
        except (learning_topics.InvalidTopic, learning_topics.TopicNotFound) as error:
            raise HTTPException(422, str(error)) from None
        except uploads.UploadConflict:
            raise HTTPException(409, CONFLICT) from None
        except uploads.SourceNotFound:
            raise HTTPException(
                404, "고칠 원문을 찾을 수 없어요. 본인이 올린 원문만 고칠 수 있어요."
            ) from None
        # 중복 파일과 수정판은 요청과 다른 공유 결정이 적용될 수 있다.
        response = []
        for result, source in zip(outcome.results, outcome.sources, strict=True):
            saved = source if result.status == "SAVED" else None
            response.append(
                UploadResult(
                    result.file_number,
                    result.file_name,
                    result.status,
                    result.failure_reason,
                    saved.sharing if saved else None,
                    bool(
                        saved
                        and saved.sharing_decided_at
                        and saved.sharing_decided_by
                        and saved.sharing_decided_by.strip()
                        and saved.sharing_decided_by == saved.uploaded_by
                    ),
                )
            )
        return response

    return router


async def _check_raw_form(request: Request, user: Annotated[User, Depends(current_user)]) -> None:
    """FastAPI의 Form(str | None)은 빈 문자열을 None으로 바꿔 원본 칸을 따로 확인한다."""
    if not user.name:
        return
    form = await request.form()
    revises_values = form.getlist("revises")
    if revises_values and (
        len(revises_values) != 1
        or not isinstance(revises_values[0], str)
        or not _SOURCE_ID.fullmatch(revises_values[0])
    ):
        raise HTTPException(422, "고칠 원문 번호를 확인해 주세요.")
    topic_values = form.getlist("topics")
    if topic_values and (len(topic_values) != 1 or not isinstance(topic_values[0], str)):
        raise HTTPException(422, "파일별 대주제를 확인해 주세요.")
    if revises_values and topic_values:
        raise HTTPException(422, "수정판은 원문의 대주제를 이어받습니다.")


async def _check_raw_topic(request: Request, user: Annotated[User, Depends(current_user)]) -> None:
    if not user.name:
        return
    values = (await request.form()).getlist("topic_id")
    if (
        len(values) != 1
        or not isinstance(values[0], str)
        or not values[0].strip()
        or "\x00" in values[0]
    ):
        raise HTTPException(422, "등록된 대주제를 확인해 주세요.")


def _parse_topics(topics: str | None, revises: str | None, file_count: int) -> list[dict[str, str]]:
    if revises is not None:
        return [{} for _ in range(file_count)]
    if topics is None:
        raise HTTPException(422, "파일마다 등록된 대주제를 골라 주세요.")
    try:
        raw = json.loads(topics)
    except (ValueError, TypeError):
        raise HTTPException(422, "파일별 대주제를 확인해 주세요.") from None
    if not isinstance(raw, list) or len(raw) != file_count:
        raise HTTPException(422, "파일별 대주제를 확인해 주세요.")
    choices: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"topic_id"}:
            raise HTTPException(422, "파일별 대주제를 확인해 주세요.")
        topic_id = item["topic_id"]
        if not isinstance(topic_id, str):
            raise HTTPException(422, "파일별 대주제를 확인해 주세요.")
        try:
            valid_category = learning_topics.validate_category(topic_id)
        except learning_topics.InvalidTopic:
            raise HTTPException(422, "파일별 대주제를 확인해 주세요.") from None
        choices.append({"topic_id": valid_category})
    return choices


def _check(file: NewFile) -> None:
    if file.sha256 is None:
        return  # .md가 아니면 그 파일만 실패로 남긴다
    if len(file.content) > MAX_BYTES:
        raise HTTPException(413, f"{file.name}: 1MB보다 큰 파일은 올릴 수 없어요.")
    try:
        text = file.content.decode("utf-8")
    except UnicodeDecodeError:
        # 그대로 받으면 한참 뒤 정제할 때 읽지 못해 멈춘다
        raise HTTPException(422, f"{file.name}: UTF-8로 저장한 뒤 다시 올려 주세요.") from None
    if not text.strip():
        raise HTTPException(422, f"{file.name}: 내용이 없는 파일은 올릴 수 없어요.")
