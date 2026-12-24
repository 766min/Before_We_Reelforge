"""Google Drive MCP 연결. 로그인은 사람이 한 번 하고, 그 뒤에는 저장한 토큰을 갱신해 쓴다."""

import asyncio
import os
import tempfile
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-untyped]

from common.config import require
from common.exceptions import FatalError, ReelforgeError, RetryableError
from common.private_folder import make_private_folder, others_allowed

# 로그인 토큰을 함께 보내므로 설정으로 바꿀 수 없게 고정한다
URL = "https://drivemcp.googleapis.com/mcp/v1"
SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
]


def _save(path: Path, credentials: Credentials) -> None:
    make_private_folder(path.parent)
    # 새 파일로 바꿔치기해 원래 파일의 넓은 권한이 남지 않게 한다. Windows는 폴더 권한을 물려받는다
    handle, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(credentials.to_json().encode())  # type: ignore[no-untyped-call]
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def login() -> None:
    """브라우저를 열어 동의를 받고 토큰을 저장한다."""
    flow = InstalledAppFlow.from_client_secrets_file(require("DRIVE_CREDENTIALS_PATH"), SCOPES)
    _save(Path(require("DRIVE_TOKEN_PATH")), flow.run_local_server(port=0))


def access_token() -> str:
    """저장한 토큰을 읽고, 만료됐으면 갱신한다. 브라우저는 열지 않는다."""
    path = Path(require("DRIVE_TOKEN_PATH"))
    again = "토큰 파일을 지우고 `python -m adapters.drive`로 다시 로그인하세요."
    # 원래 문구에 토큰이 섞일 수 있어 from None으로 끊는다
    try:
        if others_allowed(path) or others_allowed(path.parent):
            raise FatalError(
                "Drive 토큰을 다른 사용자도 열거나 바꿀 수 있어 쓰지 않습니다. 토큰 파일을 지우고 "
                "DRIVE_TOKEN_PATH를 새 폴더로 바꾼 뒤 `python -m adapters.drive`로 로그인하세요."
            )
        credentials = Credentials.from_authorized_user_file(str(path), SCOPES)  # type: ignore[no-untyped-call]
        if not credentials.valid:
            credentials.refresh(Request())
            _save(path, credentials)
    except TransportError:
        raise RetryableError("Google에 연결하지 못했습니다.") from None
    except (OSError, ValueError, RefreshError):
        raise FatalError(f"Drive 토큰을 쓸 수 없습니다. {again}") from None
    return str(credentials.token)


def connect() -> Client[Any]:
    return Client(URL, auth=BearerAuth(access_token()))


async def check() -> int:
    """DRIVE_ROOT_FOLDER_ID 바로 아래의 항목 수를 센다. 읽기만 한다."""
    root = require("DRIVE_ROOT_FOLDER_ID")
    client = connect()
    try:
        async with asyncio.timeout(30), client:
            result = await client.call_tool(
                "search_files", {"query": f"parentId = '{root}'"}, raise_on_error=False
            )
    except Exception as error:
        raise RetryableError(f"Drive MCP 호출 실패: {type(error).__name__}") from None
    if result.is_error:
        raise FatalError("Drive MCP가 폴더 조회를 거절했습니다. 계정과 API 설정을 확인하세요.")
    files = (result.structured_content or {}).get("files", [])
    if not files:
        # Drive는 볼 수 없는 폴더도 오류 없이 0건으로 답한다
        raise FatalError("폴더에서 찾은 항목이 없습니다. 폴더 ID와 공유 권한을 확인하세요.")
    return len(files)


def main() -> None:
    try:
        if not Path(require("DRIVE_TOKEN_PATH")).exists():
            login()
        print(f"Drive 연결 확인: 첫 페이지에서 {asyncio.run(check())}개 항목 조회")
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
