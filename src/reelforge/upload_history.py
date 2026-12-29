"""지난 업로드 결과 조회 API. 팀원은 본인 것만, 팀장은 설정이 켜졌을 때만 모든 사람의 것을 본다."""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response

from adapters.upload_history import Upload, recent
from adapters.users import User
from common.config import optional

from .auth import Token, current_admin, current_user, logged_in

PAGE = 20  # 임시값. 한 번에 보여 줄 업로드 수는 팀에서 아직 정하지 않았다


@dataclass(frozen=True)
class History:
    uploads: list[Upload]
    next: str | None  # 더 있으면 다음 요청의 before에 넣을 값
    all_available: bool  # 관리자이고 설정이 켜졌을 때만 true. 모든 사람의 기록을 볼 수 있다


router = APIRouter()


def _all_enabled() -> bool:
    """모든 사람의 기록 보기는 설정으로 명시적으로 켰을 때만 허용한다. 요청마다 읽는다."""
    return optional("UPLOAD_HISTORY_ADMIN_ALL", "").lower() == "true"


@router.get("/admin/uploads", dependencies=[Depends(current_admin)])
def history(token: Token = None, before: UUID | None = None) -> History:
    """최신순. before를 주면 그 업로드보다 오래된 것을 이어서 준다."""
    if not _all_enabled():
        raise HTTPException(403, "모든 사람의 업로드 기록 보기는 꺼져 있어요.")
    found = recent(PAGE + 1, str(before) if before else None, user_id=None)
    # 읽는 사이에 로그아웃했거나 권한을 잃었으면 아무것도 주지 않는다
    current_admin(current_user(logged_in(token)))
    return _page(found, before, all_available=True)


@router.get("/uploads/history")
def my_history(
    user: Annotated[User, Depends(current_user)],
    response: Response,
    token: Token = None,
    before: UUID | None = None,
) -> History:
    """로그인한 사람이 올린 것만 준다. 순서와 before는 위와 같다."""
    found = recent(PAGE + 1, str(before) if before else None, user_id=user.user_id)
    checked = current_user(logged_in(token))
    response.headers["Cache-Control"] = "no-store"
    all_available = checked.role == "ADMIN" and _all_enabled()
    return _page(found, before, all_available=all_available)


def _page(found: list[Upload], before: UUID | None, all_available: bool) -> History:
    if before and not found:
        # next는 뒤가 더 있을 때만 주므로, 비었으면 없는 업로드를 물은 것이다
        raise HTTPException(404, "이어서 볼 업로드를 찾지 못했어요. 처음부터 다시 불러와 주세요.")
    uploads = found[:PAGE]
    next_id = uploads[-1].upload_id if len(found) > PAGE else None
    return History(uploads, next_id, all_available)
