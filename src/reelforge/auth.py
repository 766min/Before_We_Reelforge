"""회원가입, 로그인과 권한 확인.

API는 current_user나 current_admin으로 누가 요청했는지 확인한다.
화면이 보낸 ID와 역할은 쓰지 않는다.
"""

import logging
import secrets
import traceback
from typing import Annotated, Any

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from fastapi.responses import RedirectResponse
from pydantic import AfterValidator, BaseModel, Field

from adapters import google_login, users
from adapters.users import Role, User
from common.exceptions import ReelforgeError

logger = logging.getLogger(__name__)

COOKIE = "reelforge_session"
STATE_COOKIE = "reelforge_google_state"
NAME_TAKEN = "다른 사람이 쓰는 이름입니다. 다른 이름을 적어 주세요."
Token = Annotated[str | None, Cookie(alias=COOKIE)]


def logged_in(token: Token = None) -> User:
    """로그인만 확인한다. 승인을 기다리는 사람도 통과하므로 다른 API에는 쓰지 않는다."""
    user = users.find(token) if token else None
    if user is None:
        raise HTTPException(401, "로그인이 필요합니다.")
    return user


def current_user(user: Annotated[User, Depends(logged_in)]) -> User:
    """승인받은 팀원이나 관리자. reviewer_id와 role은 이 값으로 채운다."""
    if user.role is None:
        raise HTTPException(403, "관리자의 승인을 기다리는 중입니다.")
    return user


def current_admin(user: Annotated[User, Depends(current_user)]) -> str:
    """로그인한 관리자의 ID."""
    if user.role != "ADMIN":
        raise HTTPException(403, "관리자만 사용할 수 있습니다.")
    return user.user_id


Email = Annotated[str, Field(pattern=users.EMAIL, max_length=254)]
Name = Annotated[str, AfterValidator(users.clean_name)]


class Signup(BaseModel, extra="forbid"):
    email: Email
    password: Annotated[
        str, Field(min_length=users.MIN_PASSWORD, max_length=users.MAX_PASSWORD, repr=False)
    ]
    name: Name


class Login(BaseModel, extra="forbid"):
    email: Email
    password: Annotated[str, Field(max_length=users.MAX_PASSWORD, repr=False)]


class NameChange(BaseModel, extra="forbid"):
    name: Name


class RoleChange(BaseModel, extra="forbid"):
    role: Role | None
    code: Annotated[str | None, Field(max_length=20)] = None  # 가입한 사람에게 받은 확인 코드


router = APIRouter()


def _remember(response: Response, name: str, value: str, seconds: int) -> None:
    # lax: Slack 링크나 구글에서 돌아올 때는 보내지고, 다른 사이트가 보낸 변경 요청에는 빠진다
    response.set_cookie(name, value, max_age=seconds, httponly=True, secure=True, samesite="lax")


@router.post("/auth/signup", status_code=204)
def signup(body: Signup) -> None:
    try:
        added = users.signup(body.email, body.password, body.name)
    except users.NameTaken:
        raise HTTPException(409, NAME_TAKEN) from None
    if not added:
        raise HTTPException(409, "이미 가입한 이메일입니다.")


@router.post("/auth/login", status_code=204)
def login(body: Login, response: Response) -> None:
    token = users.login(body.email, body.password)
    if token is None:
        raise HTTPException(401, "이메일이나 비밀번호가 틀렸습니다.")
    _remember(response, COOKIE, token, users.SESSION_HOURS * 3600)


@router.get("/auth/google")
def google() -> RedirectResponse:
    """구글 로그인 화면으로 보낸다."""
    state = secrets.token_urlsafe(32)
    try:
        response = RedirectResponse(google_login.login_url(state), 303)
    except ReelforgeError as error:
        return _unavailable(error)
    _remember(response, STATE_COOKIE, state, 600)
    return response


def _failed(reason: str) -> RedirectResponse:
    """로그인 화면으로 돌려보낸다. 안내 문구는 화면(web/app/page.tsx)이 이름을 보고 고른다."""
    return RedirectResponse(f"/?error={reason}", 303)


def _unavailable(error: ReelforgeError) -> RedirectResponse:
    """브라우저가 직접 여는 주소라 JSON 대신 로그인 화면을 보여 준다."""
    # 예외 문구에는 비공개 자료가 섞일 수 있어 종류와 코드 위치만 남긴다
    where = "".join(traceback.format_tb(error.__traceback__))
    logger.error("구글 로그인 실패: %s\n%s", type(error).__name__, where)
    return _failed("unavailable")


@router.get("/auth/google/callback")
def google_callback(
    code: str = "",
    state: str = "",
    saved: Annotated[str, Cookie(alias=STATE_COOKIE)] = "",
) -> RedirectResponse:
    """구글에서 돌아오는 주소. 이 브라우저에서 시작한 로그인만 받는다."""
    if not saved or not secrets.compare_digest(state.encode(), saved.encode()):
        return _failed("retry")
    try:
        found = google_login.identify(code) if code else None  # 취소하면 code가 없다
        if found is None:
            return _failed("google")
        token = users.google_login(found.sub, found.email)
    except ReelforgeError as error:
        return _unavailable(error)
    if token is None:
        return _failed("password")
    response = RedirectResponse("/", 303)
    _remember(response, COOKIE, token, users.SESSION_HOURS * 3600)
    response.delete_cookie(STATE_COOKIE, httponly=True, secure=True, samesite="lax")
    return response


@router.post("/auth/logout", status_code=204)
def logout(response: Response, token: Token = None) -> None:
    if token:
        users.logout(token)
    response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="lax")


@router.get("/auth/me")
def me(user: Annotated[User, Depends(logged_in)]) -> dict[str, Any]:
    return user._asdict()


@router.put("/auth/me/name", status_code=204)
def change_name(body: NameChange, user: Annotated[User, Depends(logged_in)]) -> None:
    try:
        users.set_name(user.user_id, body.name)
    except users.NameTaken:
        raise HTTPException(409, NAME_TAKEN) from None


@router.get("/admin/users", dependencies=[Depends(current_admin)])
def accounts() -> list[dict[str, Any]]:
    return users.everyone()


@router.put("/admin/users/{user_id}", status_code=204)
def change_role(
    user_id: str, body: RoleChange, admin_id: Annotated[str, Depends(current_admin)]
) -> None:
    if user_id == admin_id:
        # 마지막 관리자가 실수로 권한을 잃으면 화면에서 되돌릴 사람이 없다
        raise HTTPException(409, "자기 역할은 바꿀 수 없습니다.")
    try:
        found = users.set_role(user_id, body.role, admin_id=admin_id, code=body.code)
    except users.NotAdmin:
        raise HTTPException(403, "관리자만 사용할 수 있습니다.") from None
    except users.NotVerified:
        raise HTTPException(409, "가입한 사람에게 받은 확인 코드가 필요합니다.") from None
    if not found:
        raise HTTPException(404, "없는 계정입니다.")
