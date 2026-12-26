"""로그인, 로그아웃과 권한 확인.

API는 current_user나 current_admin으로 누가 요청했는지 확인한다.
화면이 보낸 ID와 역할은 쓰지 않는다.
"""

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from adapters import users
from adapters.users import User

COOKIE = "reelforge_session"
Token = Annotated[str | None, Cookie(alias=COOKIE)]


def current_user(token: Token = None) -> User:
    """로그인한 사람. reviewer_id와 role은 이 값으로 채운다."""
    user = users.find(token) if token else None
    if user is None:
        raise HTTPException(401, "로그인이 필요합니다.")
    return user


def current_admin(user: Annotated[User, Depends(current_user)]) -> str:
    """로그인한 관리자의 ID."""
    if user.role != "ADMIN":
        raise HTTPException(403, "관리자만 사용할 수 있습니다.")
    return user.user_id


class Login(BaseModel, extra="forbid"):
    user_id: Annotated[str, Field(pattern=users.USER_ID)]
    password: Annotated[str, Field(max_length=users.MAX_PASSWORD, repr=False)]


router = APIRouter(prefix="/auth")


@router.post("/login", status_code=204)
def login(body: Login, response: Response) -> None:
    token = users.login(body.user_id, body.password)
    if token is None:
        raise HTTPException(401, "아이디나 비밀번호가 틀렸습니다.")
    # lax: Slack 알림의 링크로 들어와도 로그인이 유지되고, 다른 사이트가 보낸 변경 요청에는 빠진다
    response.set_cookie(
        COOKIE,
        token,
        max_age=users.SESSION_HOURS * 3600,
        httponly=True,
        secure=True,
        samesite="lax",
    )


@router.post("/logout", status_code=204)
def logout(response: Response, token: Token = None) -> None:
    if token:
        users.logout(token)
    response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="lax")


@router.get("/me")
def me(user: Annotated[User, Depends(current_user)]) -> dict[str, str]:
    return user._asdict()
