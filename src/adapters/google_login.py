"""구글 계정으로 누구인지 확인한다. Drive 연결(drive.py)과 다르고, 토큰은 저장하지 않는다."""

from typing import Any, NamedTuple
from urllib.parse import urlencode

import httpx

from common.config import require
from common.exceptions import FatalError, RetryableError

# 비밀값을 함께 보내므로 설정으로 바꿀 수 없게 고정한다
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - 공개 OAuth 주소
USER_URL = "https://openidconnect.googleapis.com/v1/userinfo"


class GoogleUser(NamedTuple):
    sub: str
    email: str


def login_url(state: str) -> str:
    query = {
        "client_id": require("GOOGLE_LOGIN_CLIENT_ID"),
        "redirect_uri": require("GOOGLE_LOGIN_REDIRECT_URI"),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "prompt": "select_account",
    }
    return f"{AUTH_URL}?{urlencode(query)}"


def identify(code: str) -> GoogleUser | None:
    """구글이 돌려준 코드로 계정을 확인한다. 코드가 틀렸거나 확인 안 된 이메일이면 None."""
    form = {
        "code": code,
        "client_id": require("GOOGLE_LOGIN_CLIENT_ID"),
        "client_secret": require("GOOGLE_LOGIN_CLIENT_SECRET"),
        "redirect_uri": require("GOOGLE_LOGIN_REDIRECT_URI"),
        "grant_type": "authorization_code",
    }
    # 원래 문구에 코드나 토큰이 섞일 수 있어 from None으로 끊는다
    try:
        with _client() as client:
            answer = client.post(TOKEN_URL, data=form)
            if answer.status_code == 400 and answer.json().get("error") == "invalid_grant":
                return None  # 이미 썼거나 오래된 코드
            token = _body(answer)["access_token"]
            # 우리 서버가 구글에서 직접 받은 토큰이라 이 답을 그대로 믿을 수 있다
            user = _body(client.get(USER_URL, headers={"Authorization": f"Bearer {token}"}))
        # 구글 문서의 예시에는 문자열 "true"로도 나온다
        if user.get("email_verified") not in (True, "true"):
            return None
        return GoogleUser(user["sub"], user["email"])
    except httpx.HTTPError:
        raise RetryableError("구글에 연결하지 못했습니다.") from None
    except (KeyError, ValueError):
        raise FatalError("구글의 답을 읽을 수 없습니다.") from None


def _body(answer: httpx.Response) -> dict[str, Any]:
    if answer.status_code == 429 or answer.status_code >= 500:
        raise RetryableError(f"구글 오류: {answer.status_code}")
    if answer.status_code != 200:
        raise FatalError(f"구글 로그인 설정(GOOGLE_LOGIN_*)을 확인하세요: {answer.status_code}")
    body: dict[str, Any] = answer.json()
    return body


def _client() -> httpx.Client:
    return httpx.Client(timeout=10)
