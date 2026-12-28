"""TIL 올리기 API. 파일을 등록하고 Drive에 한 번만 저장한 뒤 파일마다 결과를 돌려준다."""

import logging
import traceback
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from adapters import resources, uploads
from adapters.save_once import save_document
from adapters.uploads import NewFile, Result, Source
from adapters.users import User
from common.config import require
from common.exceptions import FatalError, ReelforgeError
from ports.files import FileStore, Sharing

from .auth import current_user

logger = logging.getLogger(__name__)

# 임시값. 한 번에 받는 양은 팀에서 아직 정하지 않았다
MAX_FILES = 20
MAX_BYTES = 1_000_000
MAX_BODY = MAX_FILES * MAX_BYTES + 1_000_000  # 파일 이름과 다른 칸의 몫을 더한다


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


def upload_router(files: FileStore) -> APIRouter:
    """files: 원문을 저장할 곳. 폴더는 DRIVE_TIL_RAW_FOLDER_ID에 적은, 사람이 미리 만든 폴더다."""
    router = APIRouter()

    @router.post("/uploads")
    def upload(
        user: Annotated[User, Depends(current_user)],
        upload_id: Annotated[UUID, Form()],
        sharing: Annotated[Sharing, Form()],
        file: list[UploadFile],
    ) -> list[Result]:
        """답을 못 받았으면 같은 upload_id와 파일로 다시 보낸다. 두 번 저장하지 않는다.

        sharing은 올리는 사람이 직접 확인했을 때만 ALLOWED나 FORBIDDEN이다.
        """
        if not user.name:  # 정제본에 작성자로 들어간다. 화면도 이름을 먼저 묻는다
            raise HTTPException(403, "이름을 먼저 정해 주세요.")
        # 설정이 없거나 받을 수 없는 파일이 있으면 하나도 등록하지 않는다
        folder_id = require("DRIVE_TIL_RAW_FOLDER_ID")
        if len(file) > MAX_FILES:
            raise HTTPException(413, f"한 번에 {MAX_FILES}개까지 올릴 수 있어요.")
        # Drive 함수가 비동기 코드를 따로 돌려서 이 함수와 파일 읽기는 동기로 둔다
        received = [
            NewFile(one.filename or "", one.file.read(MAX_BYTES + 1), sharing) for one in file
        ]
        for one in received:
            _check(one)

        sources = uploads.add(str(upload_id), user.user_id, received)
        contents = {
            source.source_id: (source, one.content)
            for source, one in zip(sources, received, strict=True)
            if source and not source.drive_file_id
        }
        for source, content in contents.values():
            _save(files, folder_id, source, content)
        return uploads.results(str(upload_id), user.user_id)

    return router


def _check(file: NewFile) -> None:
    if file.sha256 is None:
        return  # .md가 아니면 그 파일만 실패로 남긴다
    if len(file.content) > MAX_BYTES:
        raise HTTPException(413, f"{file.name}: 1MB보다 큰 파일은 올릴 수 없어요.")
    try:
        file.content.decode("utf-8")
    except UnicodeDecodeError:
        # 그대로 받으면 한참 뒤 정제할 때 읽지 못해 멈춘다
        raise HTTPException(422, f"{file.name}: UTF-8로 저장한 뒤 다시 올려 주세요.") from None


def _save(files: FileStore, folder_id: str, source: Source, content: bytes) -> None:
    """하나가 실패해도 나머지는 저장한다. 저장됐는지 모르면 FAILED가 아니라 PENDING으로 적는다."""
    # 누가 몇 번 올려도 같은 원문이면 같은 작업이다
    target_id = f"{source.source_namespace}/{source.source_id}"
    version = int(source.revision.removeprefix("r"))
    try:
        file_id = save_document(
            files,
            content,
            kind="text/markdown",
            folder_id=folder_id,
            name=f"{source.source_namespace}-{source.source_id}-{source.revision}.md",
            resource_type="til_raw",
            target_id=target_id,
            version=version,
        )
        uploads.saved(source, file_id)
    except ReelforgeError as error:
        # 이번에 거절됐어도 앞서 보낸 요청이 저장했을 수 있다. 그때는 작업 기록이 SENT로 남아 있다
        record = resources.read(resources.operation_key("drive", "til_raw", target_id, version))
        if isinstance(error, FatalError) and (record is None or record.status == "PENDING"):
            uploads.failed(source)
        else:
            uploads.pending(source)
        # 예외 문구에는 비공개 자료가 섞일 수 있어 종류와 코드 위치만 남긴다
        where = "".join(traceback.format_tb(error.__traceback__))
        logger.error("원문 저장 실패: %s %s\n%s", source.source_id, type(error).__name__, where)
