"""Google Drive 연결. 로그인은 사람이 한 번 하고, 그 뒤에는 저장한 토큰을 갱신해 쓴다.

검색과 TIL 읽기는 MCP로, MCP가 거절하는 저장과 10MB가 넘는 내려받기, 영상 이동은
일반 Drive API로 한다.
"""

import asyncio
import base64
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any, get_args

import httpx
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
from ports.files import DocumentKind, Sharing, VideoFolder

# 로그인 토큰을 함께 보내므로 설정으로 바꿀 수 없게 고정한다
URL = "https://drivemcp.googleapis.com/mcp/v1"
API = "https://www.googleapis.com/"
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


def api() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=API,
        headers={"Authorization": f"Bearer {access_token()}"},
        timeout=httpx.Timeout(300, connect=10),
    )


_SHARED = {"supportsAllDrives": "true"}
_FOLDER = "application/vnd.google-apps.folder"
_MAX_PAGES = 20  # 이름까지 지정해 찾으므로 이보다 많으면 정상이 아니다


class DriveFiles:
    """ports.files.FileStore를 Drive로 채운다."""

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

    def new_file_id(self) -> str:
        return run(api, _new_id)

    def save_document(
        self,
        content: bytes,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        if hashlib.sha256(content).hexdigest() != sha256:
            raise FatalError("문서 내용이 넘겨받은 해시와 다릅니다.")
        metadata = _document(kind, folder_id, name, file_id)

        async def work(drive: httpx.AsyncClient) -> None:
            # 부르는 쪽이 ID를 갖고 있어, 저장됐는지 몰라도 같은 ID로 다시 부르면 된다
            await _upload(drive, metadata, content, unknown=RetryableError)
            stored = await _download_large(drive, file_id, unknown=RetryableError)
            if hashlib.sha256(stored).hexdigest() != sha256:
                # 파일이 이미 있어, 저장되지 않았다는 뜻의 FatalError를 내지 않는다
                raise ManualRequiredError(
                    "Drive의 같은 파일 ID에 다른 내용이 있습니다. 덮어쓰지 않습니다."
                )

        run(api, work)

    def check_document(
        self, sha256: str, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> None:
        stored = self.read_document(kind=kind, folder_id=folder_id, name=name, file_id=file_id)
        if hashlib.sha256(stored).hexdigest() != sha256:
            raise ManualRequiredError(f"Drive에 저장한 문서의 내용이 다릅니다: {name}")

    def read_document(
        self, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> bytes:
        metadata = _document(kind, folder_id, name, file_id)

        async def work(drive: httpx.AsyncClient) -> bytes:
            try:
                await _check_stored(drive, metadata, unknown=None)
                return await _download_large(drive, file_id, unknown=None)
            except _NotFound:
                # 계정이나 권한이 바뀌어도 404가 온다. 폴더가 보일 때만 파일이 없다고 본다
                path, query = f"drive/v3/files/{folder_id}", {"fields": "id"} | _SHARED
                await _read(drive, path, query, "폴더 확인")
                raise ManualRequiredError(f"Drive에 저장한 문서가 없습니다: {name}") from None

        return run(api, work)

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        content = read_approved(video, sha256)
        root = require("DRIVE_ROOT_FOLDER_ID")

        async def work(client: Client[Any]) -> str:
            folder = await _shared(client, await _shared(client, root, "05_media"), "pending")
            own = await _find(client, folder, run_id, is_folder=True)
            title = _video_name(version)
            async with api() as drive:
                folder = own or await _create(drive, folder, run_id, _FOLDER)
                try:
                    # 방금 만든 폴더는 비어 있다
                    file_id = await _find(client, folder, title, is_folder=False) if own else None
                    created = file_id is None
                    if file_id is None:
                        file_id = await _create(drive, folder, title, "video/mp4", content)
                    # 방금 만든 파일은 검색에 늦게 보일 수 있어, 확인이 끊기면 사람이 확인한다
                    stored = await _download_large(
                        drive, file_id, unknown=ManualRequiredError if created else None
                    )
                except RetryableError as error:
                    if own:
                        raise
                    # 다시 부를 때 새 폴더가 아직 검색되지 않으면 폴더를 하나 더 만든다
                    raise ManualRequiredError(
                        f"실행 폴더를 만든 뒤 멈췄습니다. Drive에서 {run_id} 폴더가 검색되는지"
                        f" 확인한 뒤 다시 부르세요. {error}"
                    ) from None
            if hashlib.sha256(stored).hexdigest() != sha256:
                raise FatalError(
                    "Drive의 같은 영상 버전에 다른 내용이 있습니다. 덮어쓰지 않습니다."
                )
            return file_id

        return run(connect, work)

    def move_video(
        self, file_id: str, sha256: str, run_id: str, version: int, folder: VideoFolder
    ) -> None:
        if folder not in get_args(VideoFolder) or not is_id(file_id):
            raise FatalError("옮길 폴더와 파일 ID를 확인하세요.")
        root = require("DRIVE_ROOT_FOLDER_ID")
        # 예약한 뒤 폐기할 수는 있어도, 폐기한 영상을 되살리지는 않는다
        sources = ("pending",) if folder == "approved" else ("pending", "approved")

        async def work(client: Client[Any]) -> None:
            media = await _shared(client, root, "05_media")
            target = await _shared(client, media, folder)
            allowed = []
            for source in sources:
                parent = await _shared(client, media, source)
                if found := await _find(client, parent, run_id, is_folder=True):
                    allowed.append(found)
            own = await _find(client, target, run_id, is_folder=True)
            async with api() as drive:
                stored = await _stored_video(drive, file_id, sha256, version)
                if own and stored == ([own], False):
                    return
                # 옮길 수 없는 파일이면 실행 폴더도 만들지 않는다
                _check_place(stored, allowed)
                new = own or await _create(drive, target, run_id, _FOLDER)
                (old,) = stored[0]
                try:
                    await _change(
                        drive,
                        (file_id, sha256, version),
                        allowed=[old],
                        wanted=([new], False),
                        query={"addParents": new, "removeParents": old},
                        body={},
                    )
                except (RetryableError, ManualRequiredError) as error:
                    if own:
                        raise
                    # 다시 부를 때 새 폴더가 아직 검색되지 않으면 폴더를 하나 더 만든다
                    raise ManualRequiredError(
                        f"실행 폴더를 만든 뒤 멈췄습니다. Drive의 {folder}에서 {run_id} 폴더가"
                        f" 검색되는지 확인한 뒤 다시 부르세요. {error}"
                    ) from None

        run(connect, work)

    def trash_video(self, file_id: str, sha256: str, run_id: str, version: int) -> None:
        if not is_id(file_id):
            raise FatalError("휴지통으로 보낼 파일 ID를 확인하세요.")
        root = require("DRIVE_ROOT_FOLDER_ID")

        async def work(client: Client[Any]) -> None:
            folder = await _shared(client, await _shared(client, root, "05_media"), "rejected")
            own = await _find(client, folder, run_id, is_folder=True)
            if own is None:
                raise ManualRequiredError(f"Drive의 rejected에 {run_id} 폴더가 없습니다.")
            async with api() as drive:
                await _change(
                    drive,
                    (file_id, sha256, version),
                    allowed=[own],
                    wanted=([own], True),
                    query={},
                    body={"trashed": True},
                )

        run(connect, work)


class _NotFound(FatalError):
    """404. 없거나 볼 권한이 없다."""


def _document(kind: DocumentKind, folder_id: str, name: str, file_id: str) -> dict[str, Any]:
    if kind not in get_args(DocumentKind) or not all(map(is_id, (folder_id, name, file_id))):
        raise FatalError("문서의 형식, 폴더 ID, 이름, 파일 ID를 확인하세요.")
    return {"id": file_id, "name": name, "parents": [folder_id], "mimeType": kind}


def _video_name(version: int) -> str:
    return f"video-v{version:03}.mp4"


async def _shared(client: Client[Any], parent: str, title: str) -> str:
    # 공용 폴더를 만들면 다른 실행과 동시에 두 개를 만들 수 있어, 사람이 미리 만든 것만 쓴다
    folder = await _find(client, parent, title, is_folder=True)
    if folder is None:
        raise FatalError(f"Drive에 {title} 폴더가 없습니다. 먼저 만들어 주세요.")
    return folder


async def _stored_video(
    drive: httpx.AsyncClient,
    file_id: str,
    sha256: str,
    version: int,
    *,
    unknown: type[ReelforgeError] | None = None,
) -> tuple[list[str], bool]:
    """요청한 영상이 맞는지 확인하고, 들어 있는 폴더와 휴지통에 있는지를 돌려준다.

    변경을 보낸 뒤에 확인할 때는 _read처럼 unknown을 넘긴다.
    """
    query = {"fields": "id,name,parents,mimeType,trashed,sha256Checksum"} | _SHARED
    response = await _read(drive, f"drive/v3/files/{file_id}", query, "영상 확인", unknown=unknown)
    try:
        stored = response.json()
        place = (stored.pop("parents"), stored.pop("trashed"))
    except (AttributeError, KeyError, TypeError, ValueError):
        stored = place = None
    wanted = {"id": file_id, "name": _video_name(version), "mimeType": "video/mp4"}
    if place is None or stored != wanted | {"sha256Checksum": sha256}:
        raise ManualRequiredError(
            "Drive의 파일이 요청한 영상과 다릅니다. "
            + ("이미 옮기거나 버렸을 수 있습니다." if unknown else "옮기거나 버리지 않습니다.")
        )
    return place


def _check_place(stored: tuple[list[str], bool], allowed: list[str]) -> None:
    if stored not in [([folder], False) for folder in allowed]:
        raise ManualRequiredError("Drive의 영상이 예상한 폴더에 없습니다. 위치를 확인하세요.")


async def _change(
    drive: httpx.AsyncClient,
    video: tuple[str, str, int],
    *,
    allowed: list[str],
    wanted: tuple[list[str], bool],
    query: dict[str, str],
    body: dict[str, Any],
) -> None:
    """영상의 위치를 바꾸고 다시 읽어 확인한다. 응답을 잃어도 상태를 보고 한 번만 더 보낸다.

    한 번이라도 보낸 뒤에는 이미 바뀌었을 수 있어 FatalError를 내지 않는다.
    """
    for sent in range(3):
        stored = await _stored_video(drive, *video, unknown=RetryableError if sent else None)
        if stored == wanted:
            return
        _check_place(stored, allowed)
        if sent == 2:
            break
        try:
            response = await drive.patch(
                f"drive/v3/files/{video[0]}", params=query | _SHARED, json=body
            )
        except httpx.HTTPError:
            continue
        if not response.is_success and response.status_code < 500:
            refused = _refused(response, "영상 위치 변경")
            if sent and isinstance(refused, FatalError):
                raise ManualRequiredError(f"{refused} 앞선 요청이 반영됐는지 확인하세요.")
            raise refused
    raise RetryableError("Drive 영상의 위치가 바뀌었는지 확인하지 못했습니다.")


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


async def _create(
    drive: httpx.AsyncClient, parent: str, title: str, kind: str, content: bytes | None = None
) -> str:
    metadata = {"id": await _new_id(drive), "name": title, "parents": [parent], "mimeType": kind}
    await _upload(drive, metadata, content, unknown=ManualRequiredError)
    return str(metadata["id"])


async def _new_id(drive: httpx.AsyncClient) -> str:
    query = {"count": 1, "space": "drive"}
    response = await _read(drive, "drive/v3/files/generateIds", query, "파일 ID 받기")
    try:
        file_id = response.json()["ids"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        file_id = None
    if not is_id(file_id):
        raise FatalError("Drive가 준 파일 ID를 알 수 없습니다.")
    return str(file_id)


async def _upload(
    drive: httpx.AsyncClient,
    metadata: dict[str, Any],
    content: bytes | None,
    *,
    unknown: type[ReelforgeError],
) -> None:
    """파일이나 폴더를 만든다. 같은 ID로는 하나만 생겨, 응답을 잃으면 그 ID로 한 번 더 보낸다.

    그래도 저장됐는지 모르면 unknown을 낸다.
    """
    unsure = False
    for _ in range(2):
        try:
            response = await _send(drive, metadata, content)
        except httpx.HTTPError:
            unsure = True
            continue
        except FatalError:
            if not unsure:
                raise
            break
        if response.is_success:
            return
        # 409는 앞서 보낸 요청이 이미 저장됐다는 뜻이다. 내용은 부르는 쪽이 해시로 확인한다
        if response.status_code == 409:
            await _check_stored(drive, metadata, unknown=unknown)
            return
        if response.status_code >= 500:
            unsure = True
            continue
        if not unsure:
            raise _refused(response, "저장")
        break
    # 앞 요청이 저장됐을 수 있어 새 ID로 다시 만들지 않는다
    raise unknown(f"Drive에 저장됐는지 확인하세요: {metadata['name']}")


async def _check_stored(
    drive: httpx.AsyncClient, metadata: dict[str, Any], *, unknown: type[ReelforgeError] | None
) -> None:
    query = {"fields": "id,name,parents,mimeType,trashed"} | _SHARED
    response = await _read(
        drive, f"drive/v3/files/{metadata['id']}", query, "저장 확인", unknown=unknown
    )
    try:
        stored = response.json()
    except ValueError:
        if unknown is None:
            raise FatalError("Drive 저장 확인 응답 형식이 예상과 다릅니다.") from None
        stored = None
    if stored != metadata | {"trashed": False}:
        raise ManualRequiredError(f"Drive에 저장된 것이 요청한 것과 다릅니다: {metadata['name']}")


async def _send(
    drive: httpx.AsyncClient, metadata: dict[str, Any], content: bytes | None
) -> httpx.Response:
    if content is None:
        return await drive.post("drive/v3/files", params=_SHARED, json=metadata)
    # 5MB가 넘는 파일은 올릴 주소를 먼저 받아야 한다
    response = await drive.post(
        "upload/drive/v3/files", params={"uploadType": "resumable"} | _SHARED, json=metadata
    )
    if not response.is_success:
        return response
    address = httpx.URL(response.headers.get("Location", ""))
    if (address.scheme, address.host) != ("https", httpx.URL(API).host):
        raise FatalError("Drive가 준 업로드 주소가 예상과 다릅니다.")
    return await drive.put(address, content=content, headers={"Content-Type": metadata["mimeType"]})


async def _read(
    drive: httpx.AsyncClient,
    path: str,
    query: dict[str, Any],
    what: str,
    *,
    unknown: type[ReelforgeError] | None = None,
) -> httpx.Response:
    """읽기 요청. 저장하거나 바꾼 것을 확인할 때는 unknown을 넘긴다.

    그때는 일시 오류면 unknown을, 거절이면 ManualRequiredError를 낸다.
    FatalError를 내면 저장되거나 바뀌지 않은 것으로 잘못 알 수 있다.
    """
    try:
        response = await drive.get(path, params=query)
    except httpx.HTTPError as error:
        kind = unknown or RetryableError
        raise kind(f"Drive {what} 응답을 받지 못했습니다: {type(error).__name__}") from None
    if response.is_success:
        return response
    refused = _refused(response, what)
    if unknown:
        kind = unknown if isinstance(refused, RetryableError) else ManualRequiredError
        raise kind(f"Drive {what} 요청이 실패했습니다. 앞선 요청이 반영됐는지 확인하세요.")
    raise refused


def _refused(response: httpx.Response, what: str) -> RetryableError | FatalError:
    # 서버 문구에는 파일 이름이 섞일 수 있어 넣지 않는다. 요청이 너무 많을 때는 403으로도 답한다
    code = response.status_code
    if code == 429 or code >= 500 or (code == 403 and "ateLimitExceeded" in response.text):
        return RetryableError(f"Drive {what} 요청을 지금 처리하지 못했습니다: {code}")
    kind = _NotFound if code == 404 else FatalError
    return kind(f"Drive {what} 요청이 거절됐습니다: {code}")


async def _download_large(
    drive: httpx.AsyncClient, file_id: str, *, unknown: type[ReelforgeError] | None
) -> bytes:
    path = f"drive/v3/files/{file_id}"
    return (
        await _read(drive, path, {"alt": "media"} | _SHARED, "내려받기", unknown=unknown)
    ).content


async def _download(client: Client[Any], file_id: str) -> bytes:
    data = await call(client, "download_file_content", {"fileId": file_id}, timeout=300)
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
