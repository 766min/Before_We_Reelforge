"""지난 업로드 결과 조회 API. 다른 사람의 결과가 보이므로 팀장만 쓴다.

팀 합의 전이라 서버에 붙이지 않았다 (#101).
"""

from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from adapters.upload_history import Upload, recent

from .auth import Token, current_admin, current_user, logged_in

PAGE = 20  # 임시값. 한 번에 보여 줄 업로드 수는 팀에서 아직 정하지 않았다


@dataclass(frozen=True)
class History:
    uploads: list[Upload]
    next: str | None  # 더 있으면 다음 요청의 before에 넣을 값


router = APIRouter()


@router.get("/admin/uploads", dependencies=[Depends(current_admin)])
def history(token: Token = None, before: UUID | None = None) -> History:
    """최신순. before를 주면 그 업로드보다 오래된 것을 이어서 준다."""
    found = recent(PAGE + 1, str(before) if before else None)
    # 읽는 사이에 로그아웃했거나 권한을 잃었으면 아무것도 주지 않는다
    current_admin(current_user(logged_in(token)))
    if before and not found:
        # next는 뒤가 더 있을 때만 주므로, 비었으면 없는 업로드를 물은 것이다
        raise HTTPException(404, "이어서 볼 업로드를 찾지 못했어요. 처음부터 다시 불러와 주세요.")
    uploads = found[:PAGE]
    return History(uploads, uploads[-1].upload_id if len(found) > PAGE else None)
