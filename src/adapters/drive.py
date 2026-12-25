"""Google Drive MCP 연결. 로그인은 사람이 한 번 하고, 그 뒤에는 저장한 토큰을 갱신해 쓴다."""

import asyncio
import base64
import hashlib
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

from adapters.mcp_call import call, is_id, read_approved, run
from common.config import require
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.private_folder import make_private_folder, others_allowed
from ports.files import Sharing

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


_FOLDER = "application/vnd.google-apps.folder"
_MAX_PAGES = 20  # 이름까지 지정해 찾으므로 이보다 많으면 정상이 아니다


class DriveFiles:
    """ports.files.FileStore를 Drive MCP로 채운다."""

    def read_til(self, file_id: str, sha256: str, sharing: Sharing) -> str:
        if sharing == "FORBIDDEN":
            raise FatalError("외부 공유가 금지된 원문입니다.")
        if sharing != "ALLOWED":
            raise ManualRequiredError("원문의 외부 공유 허용 여부를 먼저 정해야 합니다.")
        content = run(connect, lambda client: _download(client, file_id))
        if hashlib.sha256(content).hexdigest() != sha256:
            raise FatalError("TIL 내용이 저장할 때와 다릅니다.")
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            raise FatalError("TIL이 UTF-8 글이 아닙니다.") from None

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        content = read_approved(video, sha256)
        root = require("DRIVE_ROOT_FOLDER_ID")

        async def work(client: Client[Any]) -> str:
            folder = root
            # 공용 폴더를 만들면 다른 실행과 동시에 두 개를 만들 수 있어, 사람이 미리 만든 것만 쓴다
            for title in ("05_media", "pending"):
                shared = await _find(client, folder, title, is_folder=True)
                if shared is None:
                    raise FatalError(f"Drive에 {title} 폴더가 없습니다. 먼저 만들어 주세요.")
                folder = shared
            own = await _find(client, folder, run_id, is_folder=True)
            folder = own or await _create(client, folder, run_id, {"contentMimeType": _FOLDER})
            title = f"video-v{version:03}.mp4"
            file_id = await _find(client, folder, title, is_folder=False)
            created = file_id is None
            if file_id is None:
                file_id = await _create(
                    client,
                    folder,
                    title,
                    {
                        "base64Content": base64.b64encode(content).decode(),
                        "contentMimeType": "video/mp4",
                        "disableConversionToGoogleType": True,
                    },
                )
            # 방금 만든 파일은 검색에 늦게 보일 수 있어, 확인이 끊겨도 자동으로 다시 만들지 않는다
            stored = await _download(client, file_id, unsure=created)
            if hashlib.sha256(stored).hexdigest() != sha256:
                raise FatalError(
                    "Drive의 같은 영상 버전에 다른 내용이 있습니다. 덮어쓰지 않습니다."
                )
            return file_id

        return run(connect, work)


async def _find(client: Client[Any], parent: str, title: str, *, is_folder: bool) -> str | None:
    quoted = title.replace("\\", "\\\\").replace("'", "\\'")
    query = {"query": f"parentId = '{parent}' and title = '{quoted}'"}
    files: list[dict[str, Any]] = []
    page: dict[str, Any] = {}
    seen = set()
    # Drive는 많이 요청해도 5개씩만 준다. 끝까지 봐야 없는지, 하나뿐인지 알 수 있다
    for _ in range(_MAX_PAGES):
        data = await call(client, "search_files", query | {"excludeContentSnippets": True} | page)
        files += data.get("files", [])
        token = data.get("nextPageToken")
        if not token:
            break
        if token in seen:
            raise ManualRequiredError(f"Drive 검색이 같은 페이지를 반복합니다: {title}")
        seen.add(token)
        page = {"pageToken": token}
    else:
        raise ManualRequiredError(f"Drive 검색 결과가 너무 많아 끝까지 보지 못했습니다: {title}")
    found = [
        file
        for file in files
        if file.get("title") == title
        and not file.get("trashed")
        and (file.get("mimeType") == _FOLDER) == is_folder
    ]
    if len(found) > 1:
        raise ManualRequiredError(f"Drive에 같은 이름이 여러 개 있습니다: {title}")
    if not found:
        return None
    if not is_id(found[0].get("id")):
        raise ManualRequiredError(f"Drive에 있지만 ID를 알 수 없습니다: {title}")
    return str(found[0]["id"])


async def _create(client: Client[Any], parent: str, title: str, content: dict[str, Any]) -> str:
    # 만들어졌는데 응답만 잃었을 수 있어 자동으로 다시 만들지 않는다
    data = await call(
        client,
        "create_file",
        {"parentId": parent, "title": title} | content,
        unsure=True,
        timeout=300,
    )
    if not is_id(data.get("id")):
        raise ManualRequiredError(f"Drive에 저장됐는지 확인하세요: {title}")
    return str(data["id"])


async def _download(client: Client[Any], file_id: str, *, unsure: bool = False) -> bytes:
    data = await call(
        client, "download_file_content", {"fileId": file_id}, unsure=unsure, timeout=300
    )
    try:
        return base64.b64decode(data["content"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise FatalError("Drive 파일 응답 형식이 예상과 다릅니다.") from None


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
