"""Drive, Notion, Buffer 어댑터. 가짜 서버만 쓰고 실제 서비스는 부르지 않는다."""

import asyncio
import base64
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult

from adapters import buffer, drive, mcp_call, notion
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.files import FileStore, Sharing
from ports.publisher import PostResult, Publisher
from ports.records import Database, RecordStore

VIDEO = b"video-fake"
SHA = hashlib.sha256(VIDEO).hexdigest()


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(VIDEO)
    return path


class FakeDrive:
    """MCP의 search_files, download_file_content와 일반 API의 저장, 내려받기만 있는 Drive."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.files: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.next_token: Callable[[str], str] | None = None  # 끝나지 않는 페이지
        self.new_id: Any = "정상"
        # 단계별로 차례로 줄 실패. 숫자는 상태 코드, 글자는 403의 이유, saved는 저장한 뒤의 실패다
        self.answers: dict[str, list[Any]] = {}
        self.location = f"{drive.API}session?upload_id="
        self.sessions: dict[str, dict[str, Any]] = {}
        self.changed: dict[str, Any] = {}  # 저장된 파일 정보 중 요청과 다르게 보일 값
        monkeypatch.setenv("DRIVE_ROOT_FOLDER_ID", "root")
        # 여러 스레드가 서버 객체 하나를 나눠 쓰면 멈춰서, 실제처럼 연결마다 따로 만든다
        monkeypatch.setattr(drive, "connect", lambda: Client(self._server()))
        monkeypatch.setattr(drive, "access_token", lambda: "token-fake")
        connect = partial(httpx.AsyncClient, transport=httpx.MockTransport(self._api))
        monkeypatch.setattr(httpx, "AsyncClient", connect)

    def _server(self) -> FastMCP:
        server: FastMCP = FastMCP("fake-drive")

        @server.tool()
        def search_files(
            query: str, excludeContentSnippets: bool, pageToken: str = "0"
        ) -> dict[str, Any]:
            self.calls.append("search_files")
            found = [
                {key: value for key, value in file.items() if key != "content"}
                for file in self.files
                if query == f"parentId = '{file['parentId']}' and title = '{file['title']}'"
            ]
            # 실제 서버처럼 5개씩 주고, 없으면 files를 뺀다
            if self.next_token:
                return {"files": [], "nextPageToken": self.next_token(pageToken)}
            start = int(pageToken)
            page = {"files": found[start : start + 5]} if found else {}
            return page | ({"nextPageToken": str(start + 5)} if found[start + 5 :] else {})

        @server.tool()
        def download_file_content(fileId: str) -> dict[str, Any]:
            self.calls.append("download_file_content")
            content = next(file["content"] for file in self.files if file["id"] == fileId)
            return {"content": base64.b64encode(content).decode()}

        return server

    def _api(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer token-fake"
        path, query = request.url.path, request.url.params
        if path == "/drive/v3/files/generateIds":
            step = "generateIds"
        elif request.method == "GET":
            step = "download" if query.get("alt") == "media" else "metadata"
        else:
            step = {"PUT": "upload", "PATCH": "change"}.get(request.method, "create")
        self.calls.append(step)
        if failed := self._fail(step):
            return failed
        if step == "generateIds":
            new_id = f"new-{uuid4().hex}" if self.new_id == "정상" else self.new_id
            return httpx.Response(200, json={"ids": [new_id]})
        if step == "upload":
            return self._store(self.sessions[query["upload_id"]], request.content)
        assert query["supportsAllDrives"] == "true"
        if step == "download":
            found = [file for file in self.files if path == f"/drive/v3/files/{file['id']}"]
            if not found:
                return httpx.Response(404)
            return httpx.Response(200, content=found[0]["content"])
        if step == "metadata":
            found = [file for file in self.files if path == f"/drive/v3/files/{file['id']}"]
            if not found:
                return httpx.Response(404)
            (file,) = found
            shown = {"id": file["id"], "name": file["title"], "mimeType": file["mimeType"]}
            shown |= {"parents": [file["parentId"]], "trashed": file.get("trashed", False)}
            shown |= {"sha256Checksum": hashlib.sha256(file["content"]).hexdigest()}
            shown = {key: shown[key] for key in query["fields"].split(",")}
            return httpx.Response(200, json=shown | self.changed)
        if step == "change":
            (file,) = [file for file in self.files if path == f"/drive/v3/files/{file['id']}"]
            if "addParents" in query:
                assert query["removeParents"] == file["parentId"]
                file["parentId"] = query["addParents"]
            file |= json.loads(request.content)
            return self._fail("changed") or httpx.Response(200, json={"id": file["id"]})
        metadata = json.loads(request.content)
        if query.get("uploadType") == "resumable":
            self.sessions[metadata["id"]] = metadata
            location = self.location + (metadata["id"] if self.location.endswith("=") else "")
            return httpx.Response(200, headers={"Location": location} if location else {})
        return self._store(metadata, b"")

    def _store(self, metadata: dict[str, Any], content: bytes) -> httpx.Response:
        if any(file["id"] == metadata["id"] for file in self.files):
            return httpx.Response(409)
        (parent,) = metadata["parents"]
        file = self.add(parent, metadata["name"], metadata["mimeType"], content)
        file["id"] = metadata["id"]
        return self._fail("saved") or httpx.Response(200, json={"id": metadata["id"]})

    def _fail(self, step: str) -> httpx.Response | None:
        answers = self.answers.get(step)
        if not answers:
            return None
        answer = answers.pop(0)
        if answer is None:  # 이번에는 성공한다
            return None
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return httpx.Response(403, json={"error": {"errors": [{"reason": answer}]}})
        return httpx.Response(answer, text="secret-text")

    def add(self, parent: str, title: str, kind: str, content: bytes = b"") -> dict[str, Any]:
        file = {
            "id": f"id-{len(self.files)}",
            "parentId": parent,
            "title": title,
            "mimeType": kind,
            "content": content,
        }
        self.files.append(file)
        return file


def test_til_is_read_when_shared_and_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDrive(monkeypatch)
    text = "# 배운 것"
    file = fake.add("root", "v001.md", "text/markdown", text.encode())
    store: FileStore = drive.DriveFiles()
    sha256 = hashlib.sha256(text.encode()).hexdigest()
    assert store.read_til(file["id"], sha256, "ALLOWED") == text
    with pytest.raises(FatalError, match="다릅니다"):
        store.read_til(file["id"], SHA, "ALLOWED")


def test_til_changed_after_saving_is_never_evaluated(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDrive(monkeypatch)
    saved = "---\nstatus: null\nnormalized_ref: null\n---\n재실행에서 17/19를 확인했다."
    content_hash = hashlib.sha256(saved.encode()).hexdigest()
    changed = saved.replace("17/19", "19/19")  # 파일 ID와 머리말은 그대로다
    file = fake.add("root", "v001.md", "text/markdown", changed.encode())
    evaluated: list[str] = []
    with pytest.raises(FatalError, match="다릅니다"):
        evaluated.append(drive.DriveFiles().read_til(file["id"], content_hash, "ALLOWED"))
    assert evaluated == []


@pytest.mark.parametrize(
    ("sharing", "expected"), [("FORBIDDEN", FatalError), ("UNKNOWN", ManualRequiredError)]
)
def test_til_that_cannot_be_shared_is_not_read(
    monkeypatch: pytest.MonkeyPatch, sharing: Sharing, expected: type[ReelforgeError]
) -> None:
    fake = FakeDrive(monkeypatch)
    with pytest.raises(expected):
        drive.DriveFiles().read_til("id-0", SHA, sharing)
    assert fake.calls == []


def _shared_folders(fake: FakeDrive) -> None:
    media = fake.add("root", "05_media", drive._FOLDER)
    fake.add(media["id"], "pending", drive._FOLDER)


def test_two_runs_never_create_shared_folders(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeDrive(monkeypatch)

    def save(run_id: str) -> str:
        return drive.DriveFiles().save_video(video, SHA, run_id, 1)

    with ThreadPoolExecutor(2) as pool:
        for waiting in [pool.submit(save, run_id) for run_id in ("run-1", "run-2")]:
            with pytest.raises(FatalError, match="05_media"):
                waiting.result()
        assert fake.files == []
        _shared_folders(fake)
        assert len(set(pool.map(save, ("run-1", "run-2")))) == 2
    titles = [file["title"] for file in fake.files]
    assert titles.count("05_media") == titles.count("pending") == 1


def test_video_is_saved_once(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    store: FileStore = drive.DriveFiles()
    first = store.save_video(video, SHA, "run-1", 1)
    assert store.save_video(video, SHA, "run-1", 1) == first
    assert [file["title"] for file in fake.files] == [
        "05_media",
        "pending",
        "run-1",
        "video-v001.mp4",
    ]
    assert fake.files[3]["parentId"] == fake.files[2]["id"]


def test_video_on_a_later_page_is_found(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    folder = fake.add("id-1", "run-1", drive._FOLDER)
    for _ in range(5):
        fake.add(folder["id"], "video-v001.mp4", "video/mp4")["trashed"] = True
    saved = fake.add(folder["id"], "video-v001.mp4", "video/mp4", VIDEO)
    assert drive.DriveFiles().save_video(video, SHA, "run-1", 1) == saved["id"]
    assert not {"create", "upload"} & set(fake.calls)


@pytest.mark.parametrize(
    ("next_token", "calls"),
    [(lambda token: "same", 2), (lambda token: str(int(token) + 1), drive._MAX_PAGES)],
)
def test_endless_pages_stop_without_creating(
    monkeypatch: pytest.MonkeyPatch, video: Path, next_token: Callable[[str], str], calls: int
) -> None:
    fake = FakeDrive(monkeypatch)
    fake.next_token = next_token
    with pytest.raises(ManualRequiredError):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert fake.calls == ["search_files"] * calls


BAD_IDS = ["", " ", None, 7]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_bad_drive_id_is_not_success(
    monkeypatch: pytest.MonkeyPatch, video: Path, bad: Any
) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    fake.new_id = bad
    with pytest.raises(FatalError, match="파일 ID"):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    fake.add("id-1", "run-1", drive._FOLDER)["id"] = bad
    with pytest.raises(ManualRequiredError, match="ID를 알 수 없습니다"):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "create" not in fake.calls


def test_same_version_with_other_content_is_refused(
    monkeypatch: pytest.MonkeyPatch, video: Path
) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    video.write_bytes(b"other")
    with pytest.raises(FatalError, match="덮어쓰지"):
        drive.DriveFiles().save_video(video, hashlib.sha256(b"other").hexdigest(), "run-1", 1)
    assert fake.files[-1]["content"] == VIDEO


def _run_folder(fake: FakeDrive) -> None:
    _shared_folders(fake)
    fake.add("id-1", "run-1", drive._FOLDER)


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("token-fake"), 503])
def test_lost_answer_does_not_save_twice(
    monkeypatch: pytest.MonkeyPatch, video: Path, answer: Exception | int
) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    fake.answers["saved"] = [answer, answer]  # 폴더와 영상 모두 저장된 뒤 응답을 잃는다
    file_id = drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert [file["title"] for file in fake.files[2:]] == ["run-1", "video-v001.mp4"]
    assert fake.files[3]["id"] == file_id


@pytest.mark.parametrize("last", [httpx.ConnectTimeout("token-fake"), 503, 400])
def test_unknown_save_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, video: Path, last: Exception | int
) -> None:
    fake = FakeDrive(monkeypatch)
    _run_folder(fake)
    fake.answers["upload"] = [httpx.ReadTimeout("token-fake"), last]
    with pytest.raises(ManualRequiredError) as caught:
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "token-fake" not in str(caught.value)
    assert fake.calls.count("upload") == 2 and len(fake.files) == 3


@pytest.mark.parametrize("location", ["", "https://example.com/u?upload_id=x"])
@pytest.mark.parametrize("stored", [True, False])
def test_bad_address_after_a_lost_answer_is_still_unknown(
    monkeypatch: pytest.MonkeyPatch, video: Path, location: str, stored: bool
) -> None:
    fake = FakeDrive(monkeypatch)
    _run_folder(fake)
    fake.answers["saved" if stored else "upload"] = [httpx.ReadTimeout("token-fake")]
    send = drive._send

    async def once(*args: Any) -> httpx.Response:
        try:
            return await send(*args)
        finally:
            fake.location = location  # 두 번째 요청부터 주소가 잘못 온다

    monkeypatch.setattr(drive, "_send", once)
    with pytest.raises(ManualRequiredError, match="저장됐는지"):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert fake.calls.count("create") == 2 and fake.calls.count("upload") == 1


@pytest.mark.parametrize(
    ("step", "answers"),
    [
        ("generateIds", [None, 503]),
        ("generateIds", [None, httpx.ReadTimeout("token-fake")]),
        ("create", [None, 429]),
        ("upload", ["userRateLimitExceeded"]),
    ],
)
def test_failure_after_making_the_run_folder_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, video: Path, step: str, answers: list[Any]
) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    fake.answers[step] = answers
    with pytest.raises(ManualRequiredError, match="실행 폴더") as caught:
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "token-fake" not in str(caught.value)
    assert [file["title"] for file in fake.files[2:]] == ["run-1"]
    # 사람이 폴더를 확인한 뒤 다시 부르면 그 폴더에 저장한다
    file_id = drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert [file["title"] for file in fake.files[2:]] == ["run-1", "video-v001.mp4"]
    assert fake.files[3]["id"] == file_id


def test_new_run_folder_is_used_before_search_shows_it(
    monkeypatch: pytest.MonkeyPatch, video: Path
) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    find = drive._find

    async def late(client: Any, parent: str, title: str, *, is_folder: bool) -> str | None:
        assert parent in ("root", "id-0", "id-1"), "방금 만든 폴더는 비어 있어 검색하지 않는다"
        return await find(client, parent, title, is_folder=is_folder)

    monkeypatch.setattr(drive, "_find", late)
    file_id = drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert [file["id"] for file in fake.files[3:]] == [file_id]


@pytest.mark.parametrize(
    "changed",
    [
        {"id": "other"},
        {"parents": ["other"]},
        {"parents": None},
        {"mimeType": "text/plain"},
        {"trashed": True},
    ],
)
@pytest.mark.parametrize("folder", [True, False])
def test_already_stored_item_must_be_the_same(
    monkeypatch: pytest.MonkeyPatch, video: Path, changed: dict[str, Any], folder: bool
) -> None:
    fake = FakeDrive(monkeypatch)
    (_shared_folders if folder else _run_folder)(fake)
    fake.answers["saved"] = [httpx.ReadTimeout("token-fake")]
    fake.changed = changed
    with pytest.raises(ManualRequiredError, match="요청한 것과"):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "download" not in fake.calls and fake.calls.count("upload") == (0 if folder else 2)


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("token-fake"), 404, 503])
def test_already_stored_item_that_cannot_be_checked_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, video: Path, answer: Exception | int
) -> None:
    fake = FakeDrive(monkeypatch)
    _shared_folders(fake)
    fake.answers |= {"saved": [503], "metadata": [answer]}
    with pytest.raises(ManualRequiredError):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "upload" not in fake.calls


@pytest.mark.parametrize(
    ("step", "answer", "expected"),
    [
        ("upload", 403, FatalError),
        ("upload", 429, RetryableError),
        ("upload", "userRateLimitExceeded", RetryableError),
        ("generateIds", 401, FatalError),
        ("generateIds", 503, RetryableError),
        ("generateIds", httpx.ReadTimeout("token-fake"), RetryableError),
    ],
)
def test_refused_save_can_be_told_from_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch,
    video: Path,
    step: str,
    answer: Exception | int | str,
    expected: type[ReelforgeError],
) -> None:
    fake = FakeDrive(monkeypatch)
    _run_folder(fake)
    fake.answers[step] = [answer]
    with pytest.raises(expected) as caught:
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "token-fake" not in str(caught.value) and "secret-text" not in str(caught.value)
    assert fake.calls.count(step) == 1 and len(fake.files) == 3


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("token-fake"), 404, 503])
def test_new_video_that_cannot_be_checked_is_found_later(
    monkeypatch: pytest.MonkeyPatch, video: Path, answer: Exception | int
) -> None:
    fake = FakeDrive(monkeypatch)
    _run_folder(fake)
    fake.answers["download"] = [answer]
    with pytest.raises(ManualRequiredError):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    fake.answers["download"] = [503]
    with pytest.raises(RetryableError):  # 이미 있던 파일은 읽기만 하므로 다시 해도 된다
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert drive.DriveFiles().save_video(video, SHA, "run-1", 1) == fake.files[3]["id"]
    assert fake.calls.count("upload") == 1


@pytest.mark.parametrize(
    "location", ["", "https://example.com/u?upload_id=x", "http://www.googleapis.com/u"]
)
def test_video_is_not_sent_to_another_address(
    monkeypatch: pytest.MonkeyPatch, video: Path, location: str
) -> None:
    fake = FakeDrive(monkeypatch)
    _run_folder(fake)
    fake.location = location
    with pytest.raises(FatalError, match="업로드 주소"):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert "upload" not in fake.calls


def test_changed_video_is_not_sent_anywhere(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeDrive(monkeypatch)
    video.write_bytes(b"changed")
    with pytest.raises(FatalError, match="승인"):
        drive.DriveFiles().save_video(video, SHA, "run-1", 1)
    assert fake.calls == []


def _saved_video(fake: FakeDrive, folder: str = "pending", *, target: bool = True) -> str:
    """folder/run-1에 저장된 영상의 ID. target이면 나머지 폴더에도 run-1이 있다."""
    media = fake.add("root", "05_media", drive._FOLDER)["id"]
    video = ""
    for title in ("pending", "approved", "rejected"):
        shared = fake.add(media, title, drive._FOLDER)["id"]
        if target or title == folder:
            own = fake.add(shared, "run-1", drive._FOLDER)["id"]
            if title == folder:
                video = fake.add(own, "video-v001.mp4", "video/mp4", VIDEO)["id"]
    return video


def _place(fake: FakeDrive, file_id: str) -> tuple[str, str, bool]:
    files = {file["id"]: file for file in fake.files}
    own = files[files[file_id]["parentId"]]
    return files[own["parentId"]]["title"], own["title"], files[file_id].get("trashed", False)


def _move(file_id: str, folder: Any, **changed: Any) -> None:
    values: dict[str, Any] = {"sha256": SHA, "run_id": "run-1", "version": 1} | changed
    store: FileStore = drive.DriveFiles()
    store.move_video(file_id, folder=folder, **values)


def _trash(file_id: str, **changed: Any) -> None:
    values: dict[str, Any] = {"sha256": SHA, "run_id": "run-1", "version": 1} | changed
    store: FileStore = drive.DriveFiles()
    store.trash_video(file_id, **values)


@pytest.mark.parametrize("target", [True, False])
def test_video_moves_from_pending_to_trash_once(
    monkeypatch: pytest.MonkeyPatch, target: bool
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake, target=target)
    for folder in ("approved", "rejected"):
        for _ in range(2):  # 다시 불러도 한 번만 옮긴다
            _move(file_id, folder)
            assert _place(fake, file_id) == (folder, "run-1", False)
    for _ in range(2):
        _trash(file_id)
        assert _place(fake, file_id) == ("rejected", "run-1", True)
    assert fake.calls.count("change") == 3
    assert [file["title"] for file in fake.files].count("run-1") == 3
    assert next(file for file in fake.files if file["id"] == file_id)["content"] == VIDEO


@pytest.mark.parametrize("step", ["change", "changed"])
@pytest.mark.parametrize("answer", [httpx.ReadTimeout("token-fake"), 503])
def test_lost_move_or_trash_answer_is_checked_before_sending_again(
    monkeypatch: pytest.MonkeyPatch, step: str, answer: Exception | int
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake)
    sent = 2 if step == "change" else 1  # 이미 바뀌었으면 다시 보내지 않는다
    fake.answers[step] = [answer]
    _move(file_id, "rejected")
    assert fake.calls.count("change") == sent
    fake.answers[step] = [answer]
    _trash(file_id)
    assert _place(fake, file_id) == ("rejected", "run-1", True)
    assert fake.calls.count("change") == sent * 2


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ({"change": [503, httpx.ReadTimeout("token-fake")]}, RetryableError),
        ({"change": [429]}, RetryableError),
        ({"change": [403]}, FatalError),
        ({"metadata": [503]}, RetryableError),
        ({"metadata": [404]}, FatalError),
    ],
)
def test_failed_move_can_be_called_again(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[Any]], expected: type[ReelforgeError]
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake)
    fake.answers = answers
    with pytest.raises(expected) as caught:
        _move(file_id, "approved")
    assert "token-fake" not in str(caught.value) and "secret-text" not in str(caught.value)
    assert _place(fake, file_id) == ("pending", "run-1", False)
    _move(file_id, "approved")
    assert _place(fake, file_id) == ("approved", "run-1", False)


@pytest.mark.parametrize(
    "answers",
    [{"change": [503, 503]}, {"metadata": [None, None, 503]}, {"metadata": [None, None, 404]}],
)
def test_unfinished_move_after_making_a_folder_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[Any]]
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake, target=False)
    fake.answers = answers
    with pytest.raises(ManualRequiredError, match="run-1"):
        _move(file_id, "approved")
    _move(file_id, "approved")
    assert _place(fake, file_id) == ("approved", "run-1", False)
    assert fake.calls.count("create") == 1


@pytest.mark.parametrize(
    ("answers", "expected", "done"),
    [
        # 바꾸기 전에 읽지 못했다
        ({"metadata": [403]}, FatalError, False),
        ({"metadata": [404]}, FatalError, False),
        # 바꾼 뒤에 읽지 못했다
        ({"changed": [None], "metadata": [None, 403]}, ManualRequiredError, True),
        ({"changed": [None], "metadata": [None, 404]}, ManualRequiredError, True),
        ({"changed": [503], "metadata": [None, 404]}, ManualRequiredError, True),
        ({"changed": [None], "metadata": [None, 503]}, RetryableError, True),
        # 첫 응답을 잃고, 다시 보낸 요청이 거절됐다
        ({"change": [503, 403]}, ManualRequiredError, False),
        ({"change": [httpx.ReadTimeout("token-fake"), 404]}, ManualRequiredError, False),
        ({"change": [503, 429]}, RetryableError, False),
    ],
)
@pytest.mark.parametrize("trash", [True, False])
def test_refusal_after_a_change_was_sent_is_not_reported_as_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    trash: bool,
    answers: dict[str, list[Any]],
    expected: type[ReelforgeError],
    done: bool,
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake, "rejected" if trash else "pending")
    # move_video는 폴더를 고르려고 한 번 더 읽는다
    first = [] if trash or answers.get("metadata", [None])[0] else [None]
    fake.answers = {step: list(given) for step, given in answers.items()}  # 쓰면서 비운다
    fake.answers["metadata"] = first + answers.get("metadata", [])
    call = partial(_trash, file_id) if trash else partial(_move, file_id, "approved")
    wanted = ("rejected", "run-1", True) if trash else ("approved", "run-1", False)
    with pytest.raises(expected) as caught:
        call()
    assert "token-fake" not in str(caught.value) and "secret-text" not in str(caught.value)
    assert (_place(fake, file_id) == wanted) is done
    fake.answers = {}
    sent = fake.calls.count("change")
    call()  # 같은 인자로 다시 부르면 이어 가고, 이미 바뀌었으면 보내지 않는다
    assert _place(fake, file_id) == wanted
    assert fake.calls.count("change") == sent + (not done)


@pytest.mark.parametrize("changed", [{"content": b"other"}, {"parentId": "elsewhere"}])
def test_video_changed_just_before_trashing_is_left_to_a_person(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    # Drive에는 조건부 변경이 없어 막지는 못한다. 끝난 일로 넘기지 않는지만 본다
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake, "rejected")
    file = next(file for file in fake.files if file["id"] == file_id)
    fail = fake._fail

    def change_first(step: str) -> httpx.Response | None:
        if step == "change":
            file.update(changed)
        return fail(step)

    monkeypatch.setattr(fake, "_fail", change_first)
    with pytest.raises(ManualRequiredError):
        _trash(file_id)
    assert file["trashed"] and fake.calls.count("change") == 1


@pytest.mark.parametrize("changed", [{"sha256": "0" * 64}, {"version": 2}, {"run_id": "run-2"}])
def test_other_video_is_never_moved_or_trashed(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake)
    with pytest.raises(ManualRequiredError):
        _move(file_id, "approved", **changed)
    assert not {"change", "create"} & set(fake.calls)
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake, "rejected")
    with pytest.raises(ManualRequiredError):
        _trash(file_id, **changed)
    assert "change" not in fake.calls


@pytest.mark.parametrize("target", [True, False])
def test_rejected_video_is_not_restored_and_only_rejected_is_trashed(
    monkeypatch: pytest.MonkeyPatch, target: bool
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake, "rejected", target=target)
    with pytest.raises(ManualRequiredError):
        _move(file_id, "approved")
    assert not {"change", "create"} & set(fake.calls)
    for folder in ("pending", "approved"):
        fake = FakeDrive(monkeypatch)
        file_id = _saved_video(fake, folder, target=target)
        with pytest.raises(ManualRequiredError):
            _trash(file_id)
        assert "change" not in fake.calls


@pytest.mark.parametrize(
    "shown", [{"parents": ["id-1", "id-2"]}, {"parents": None}, {"sha256Checksum": None}]
)
def test_video_with_unclear_state_is_not_changed(
    monkeypatch: pytest.MonkeyPatch, shown: dict[str, Any]
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake)
    fake.changed = shown
    with pytest.raises(ManualRequiredError):
        _move(file_id, "rejected")
    assert "change" not in fake.calls


def test_trashed_video_is_not_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = _saved_video(fake)
    next(file for file in fake.files if file["id"] == file_id)["trashed"] = True
    with pytest.raises(ManualRequiredError):
        _move(file_id, "approved")
    assert "change" not in fake.calls


@pytest.mark.parametrize(("file_id", "folder"), [("id-1", "pending"), (" ", "approved")])
def test_bad_move_request_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, file_id: str, folder: str
) -> None:
    fake = FakeDrive(monkeypatch)
    with pytest.raises(FatalError):
        _move(file_id, folder)
    with pytest.raises(FatalError):
        _trash(" ")
    assert fake.calls == []


def test_missing_shared_folder_is_not_created_when_moving(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDrive(monkeypatch)
    _run_folder(fake)
    with pytest.raises(FatalError, match="approved"):
        _move("id-9", "approved")
    with pytest.raises(FatalError, match="rejected"):
        _trash("id-9")
    assert set(fake.calls) == {"search_files"}


def _save_document(content: bytes = VIDEO, **changed: Any) -> None:
    values = {"kind": "text/markdown", "folder_id": "root", "name": "v001.md", "file_id": "doc-1"}
    values |= {"sha256": hashlib.sha256(content).hexdigest()} | changed
    store: FileStore = drive.DriveFiles()
    store.save_document(content, values.pop("sha256"), **values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kind", "name"), [("text/markdown", "v001.md"), ("application/json", "v001.json")]
)
def test_document_is_saved_once_with_the_given_id(
    monkeypatch: pytest.MonkeyPatch, kind: str, name: str
) -> None:
    fake = FakeDrive(monkeypatch)
    file_id = drive.DriveFiles().new_file_id()
    for _ in range(2):  # 재시작한 뒤 같은 인자로 다시 불러도 된다
        _save_document(kind=kind, name=name, file_id=file_id)
    (file,) = fake.files
    assert (file["id"], file["title"], file["mimeType"]) == (file_id, name, kind)
    assert (file["parentId"], file["content"]) == ("root", VIDEO)
    assert fake.calls.count("generateIds") == 1


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("token-fake"), 503])
@pytest.mark.parametrize("step", ["saved", "upload"])
def test_document_with_a_lost_answer_is_sent_again_with_the_same_id(
    monkeypatch: pytest.MonkeyPatch, step: str, answer: Exception | int
) -> None:
    fake = FakeDrive(monkeypatch)
    fake.answers[step] = [answer]
    _save_document()
    assert [file["id"] for file in fake.files] == ["doc-1"]


@pytest.mark.parametrize(
    "answers",
    [
        {"upload": [503, 503]},
        {"upload": [httpx.ReadTimeout("token-fake"), 400]},
        {"saved": [503], "metadata": [503]},
        {"download": [httpx.ReadTimeout("token-fake")]},
        {"create": [429]},
    ],
)
def test_unfinished_document_can_be_called_again(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[Any]]
) -> None:
    fake = FakeDrive(monkeypatch)
    fake.answers = answers
    with pytest.raises(RetryableError) as caught:
        _save_document()
    assert "token-fake" not in str(caught.value)
    _save_document()
    assert [file["id"] for file in fake.files] == ["doc-1"]


@pytest.mark.parametrize(
    "answers",
    [
        {"download": [403]},
        {"download": [404]},
        {"saved": [503], "metadata": [403]},
        {"saved": [503], "metadata": [404]},
        {"saved": [503], "download": [404]},
    ],
)
def test_saved_document_that_cannot_be_checked_is_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[Any]]
) -> None:
    fake = FakeDrive(monkeypatch)
    fake.answers = answers
    with pytest.raises(ManualRequiredError, match="반영됐는지"):
        _save_document()
    assert [file["id"] for file in fake.files] == ["doc-1"]
    _save_document()  # 사람이 확인한 뒤 같은 ID로 이어 간다
    assert [file["id"] for file in fake.files] == ["doc-1"]


def test_document_never_overwrites_the_same_id(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDrive(monkeypatch)
    _save_document()
    with pytest.raises(ManualRequiredError, match="덮어쓰지"):
        _save_document(b"other")
    with pytest.raises(ManualRequiredError, match="요청한 것과"):
        _save_document(name="v002.md")
    fake.files[0]["trashed"] = True
    with pytest.raises(ManualRequiredError, match="요청한 것과"):
        _save_document()
    assert [file["content"] for file in fake.files] == [VIDEO]


def test_refused_document_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDrive(monkeypatch)
    fake.answers["create"] = [404]
    with pytest.raises(FatalError) as caught:
        _save_document()
    assert "secret-text" not in str(caught.value)
    assert fake.calls == ["create"] and fake.files == []


@pytest.mark.parametrize(
    "changed",
    [{"sha256": "0" * 64}, {"kind": "text/html"}, {"folder_id": ""}, {"name": " "}]
    + [{"file_id": bad} for bad in BAD_IDS],
)
def test_wrong_document_never_reaches_drive(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    fake = FakeDrive(monkeypatch)
    with pytest.raises(FatalError):
        _save_document(**changed)
    assert fake.calls == []


def _check_document(fake: FakeDrive, **changed: Any) -> list[str]:
    """저장이 끝난 문서를 확인하고, 그동안 보낸 요청을 돌려준다."""
    values = {"kind": "text/markdown", "folder_id": "id-0", "name": "v001.md", "file_id": "doc-1"}
    fake.calls.clear()
    store: FileStore = drive.DriveFiles()
    store.check_document(SHA, **(values | changed))  # type: ignore[arg-type]
    return fake.calls


@pytest.fixture
def saved_document(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    fake = FakeDrive(monkeypatch)
    fake.add("root", "til", "application/vnd.google-apps.folder")
    _save_document(folder_id="id-0")
    return fake


def test_finished_document_is_only_read(saved_document: FakeDrive) -> None:
    assert _check_document(saved_document) == ["metadata", "download"]


@pytest.mark.parametrize(
    "changed",
    [{"id": "gone"}, {"trashed": True}, {"parentId": "other"}, {"title": "v002.md"}]
    + [{"mimeType": "text/plain"}, {"content": b"other"}],
)
def test_finished_document_that_is_gone_or_changed_needs_a_person(
    saved_document: FakeDrive, changed: dict[str, Any]
) -> None:
    saved_document.files[1] |= changed
    with pytest.raises(ManualRequiredError, match="없습니다|다릅니다"):
        _check_document(saved_document)
    assert set(saved_document.calls) <= {"metadata", "download"}


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ({"metadata": [httpx.ReadTimeout("token-fake")]}, RetryableError),
        ({"metadata": [503]}, RetryableError),
        ({"metadata": [429]}, RetryableError),
        ({"metadata": ["userRateLimitExceeded"]}, RetryableError),
        ({"metadata": [401]}, FatalError),
        ({"metadata": [403]}, FatalError),
        ({"metadata": [200]}, FatalError),  # 읽을 수 없는 응답
        (
            {"metadata": [404, 404]},
            FatalError,
        ),  # 폴더도 안 보이면 계정이나 권한이 바뀐 것일 수 있다
        ({"metadata": [404, 503]}, RetryableError),
        ({"download": [503]}, RetryableError),
        ({"download": [403]}, FatalError),
    ],
)
def test_failed_look_at_a_finished_document_says_nothing_about_it(
    saved_document: FakeDrive, answers: dict[str, list[Any]], expected: type[ReelforgeError]
) -> None:
    saved_document.answers = answers
    with pytest.raises(expected) as caught:
        _check_document(saved_document)
    assert "token-fake" not in str(caught.value) and "secret-text" not in str(caught.value)
    assert set(saved_document.calls) <= {"metadata", "download"}


def test_finished_document_is_read_by_id(saved_document: FakeDrive) -> None:
    saved_document.calls.clear()
    store: FileStore = drive.DriveFiles()
    read = partial(store.read_document, kind="text/markdown", folder_id="id-0", file_id="doc-1")
    assert read(name="v001.md") == VIDEO
    assert saved_document.calls == ["metadata", "download"]
    with pytest.raises(ManualRequiredError, match="다릅니다"):
        read(name="v002.md")


def test_wrong_check_never_reaches_drive(saved_document: FakeDrive) -> None:
    with pytest.raises(FatalError):
        _check_document(saved_document, name=" ")
    assert saved_document.calls == []


KEY: dict[str, str | int] = {"Video ID": "video-1", "Video Version": 2}


PAGE_URL = "https://www.notion.so/26ab1f9f4c5f80b18d3bd10a6b1d2f4e"
NEW_ID = "46ab1f9f-4c5f-80b1-8d3b-d10a6b1d2f4e"
NEW_URL = f"https://www.notion.so/{NEW_ID.replace('-', '')}"


class FakeNotion:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *rows: dict[str, Any],
        source: str = "publications-fake",
    ) -> None:
        self.rows = list(rows)
        self.queries: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.ignore_update = False
        self.update_error = ""  # 바꾸고 나서(ignore_update면 바꾸지 않고) 돌려줄 오류
        self.update_answer: Any = None  # 바꾼 뒤 돌려줄 다른 응답
        self.stale = 0  # 바꾼 값이 보이지 않는 읽기 횟수
        self.created: list[dict[str, Any]] = []
        self.refusal = ""  # 만들지 않고 돌려줄 오류
        self.lost = False  # 만든 뒤 응답을 잃는다
        self.hidden = 0  # 만든 행이 보이지 않는 읽기 횟수
        self.more: dict[str, Any] = {"has_more": False}
        self.query_error = ""  # 조회에 돌려줄 오류
        self.fetched: list[str] = []  # 직접 읽은 페이지
        # 아래 값은 쓴 뒤의 읽기에만 쓴다. early면 쓰기 전의 읽기에도 쓴다
        self.early = False
        self.fetch_error = ""  # 페이지를 읽을 때 돌려줄 오류
        self.raw = ""  # 페이지 대신 돌려줄 글
        self.parent = ""  # 읽은 페이지가 속한 데이터 소스. 비우면 조회한 곳
        self.shown: dict[str, Any] = {}  # 읽은 페이지에서만 다르게 보일 값
        self.edit: Callable[[str], str] = lambda text: text  # 읽은 페이지의 글을 바꾼다
        self.answer: dict[str, Any] = {}  # 읽은 페이지 응답의 바깥 값을 바꾼다
        self.made: dict[str, Any] = {"pages": [{"id": NEW_ID, "url": NEW_URL}]}
        server = FastMCP("fake-notion")

        @server.tool(name="notion-query-data-sources")
        def query(data: dict[str, Any]) -> dict[str, Any]:
            self.queries.append(data)
            if self.query_error:
                raise ToolError(self.query_error)
            rows = self.rows
            if source == "personas-fake":
                filters = data["filter"]["filters"]
                rows = [
                    row
                    for row in rows
                    if all(row.get(f["property"]) == f["value"]["value"] for f in filters)
                ]
            return {"results": rows} | self.more

        @server.tool(name="notion-fetch")
        def fetch(id: str) -> Any:
            self.fetched.append(id)
            changed = self.early or bool(self.created or self.updates)
            if changed and self.fetch_error:
                raise ToolError(self.fetch_error)
            if changed and self.raw:
                return self.raw
            if self.hidden:
                self.hidden -= 1
                raise ToolError('{"code":"object_not_found"}')
            row = next(
                row for row in self.rows if notion._page_ids(row["url"]) == notion._page_ids(id)
            )
            if self.updates and self.stale:
                self.stale -= 1
                row = self.before
            row = row | (self.shown if changed else {})
            parent = (changed and self.parent) or self.queries[-1]["data_source_url"]
            text = (
                f'Here is the result:\n<page url="{row["url"]}">\n<ancestor-path>\n'
                f'<parent-data-source url="{parent}" name="영상"/>\n'
                f'<ancestor-2-database url="https://example.com/db" title="영상"/>\n'
                f"</ancestor-path>\n<properties>\n{json.dumps(row)}\n</properties>\n"
                "<blank-page>\n</page>"
            )
            page = {"metadata": {"type": "page"}, "title": "영상", "url": row["url"] + "?pvs=204"}
            if not changed:
                return page | {"text": text}
            return page | {"text": self.edit(text)} | self.answer

        @server.tool(name="notion-create-pages")
        def create(
            parent: dict[str, str], pages: list[dict[str, Any]], allow_async: bool
        ) -> dict[str, Any]:
            assert parent == {"type": "data_source_id", "data_source_id": source}
            assert allow_async is False
            if self.refusal:
                raise ToolError(self.refusal)
            (page,) = pages
            self.created.append(page["properties"])
            self.rows.append({"url": NEW_URL} | page["properties"])
            if self.lost:
                raise ToolError("token-fake 502")
            return self.made

        @server.tool(name="notion-update-page")
        def update(page_id: str, command: str, properties: dict[str, Any]) -> Any:
            assert (page_id, command) == (self.rows[0]["url"], "update_properties")
            self.before = dict(self.rows[0])
            self.updates.append(properties)
            if not self.ignore_update:
                self.rows[0] |= properties
            if self.update_error:
                raise ToolError(self.update_error)
            return self.update_answer or {"page_id": page_id}

        for name in notion.DATA_SOURCES:
            monkeypatch.setenv(name, f"{name.split('_')[1].lower()}-fake")
        monkeypatch.setattr(notion, "connect", lambda: Client(server))


def _row(**changed: Any) -> dict[str, Any]:
    row = {"url": PAGE_URL, "Review Decision": "PENDING"}
    return row | {"Publish Status": "NOT_STARTED"} | KEY | changed


@pytest.mark.parametrize("source_id", [None, "publications-fake"])
def test_data_source_changed_while_working_is_not_used(
    monkeypatch: pytest.MonkeyPatch, source_id: str | None
) -> None:
    fake = FakeNotion(monkeypatch)
    read: list[str] = []

    def changed_after_reading(name: str) -> str:
        read.append(name)
        return "publications-fake" if len(read) == 1 else "other-fake"

    monkeypatch.setattr(notion, "require", changed_after_reading)
    store: RecordStore = notion.NotionRecords()
    store.create("Publications", NEW, source_id=source_id)
    read.clear()
    assert store.find("Publications", KEY, source_id=source_id)
    assert len(read) == len(fake.created) == 1
    assert {query["data_source_url"] for query in fake.queries} == {
        "collection://publications-fake"
    }


def test_status_change_is_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row())
    store: RecordStore = notion.NotionRecords()
    store.set_status("Publications", KEY, "Review Decision", "APPROVED")
    store.set_status("Publications", KEY, "Review Decision", "APPROVED")
    assert fake.updates == [{"Review Decision": "APPROVED"}]
    row = store.find("Publications", KEY)
    assert row is not None and row["Review Decision"] == "APPROVED"
    assert fake.queries[0]["data_source_url"] == "collection://publications-fake"
    assert [
        (item["property"], item["propertyType"], item["operator"], item["value"]["value"])
        for item in fake.queries[0]["filter"]["filters"]
    ] == [
        ("Video ID", "text", "string_is", "video-1"),
        ("Video Version", "number", "number_equals", 2),
    ]


def test_only_the_given_data_source_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row())
    store: RecordStore = notion.NotionRecords()
    monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", "collection://AB-CD")
    first = store.source_id("Publications")
    assert store.find("Publications", KEY, source_id=first)
    monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", "abcd")
    assert store.source_id("Publications") == first
    monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", "other")
    fake.queries.clear()
    with pytest.raises(FatalError, match="바뀌었습니다"):
        store.find("Publications", KEY, source_id=first)
    with pytest.raises(FatalError, match="바뀌었습니다"):
        store.create("Publications", NEW, source_id=first)
    assert fake.queries == fake.created == []


def test_status_that_did_not_change_needs_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row())
    fake.ignore_update = True
    with pytest.raises(ManualRequiredError):
        notion.NotionRecords().set_status("Publications", KEY, "Review Decision", "APPROVED")


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], FatalError),
        ([_row(), _row()], ManualRequiredError),
        ([_row(**{"Video Version": 1})], FatalError),
    ],
)
def test_wrong_rows_are_not_updated(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], expected: type[ReelforgeError]
) -> None:
    fake = FakeNotion(monkeypatch, *rows)
    with pytest.raises(expected):
        notion.NotionRecords().set_status("Publications", KEY, "Review Decision", "APPROVED")
    assert fake.updates == []


@pytest.mark.parametrize(
    ("more", "expected"),
    [({"has_more": True, "next_cursor": "c"}, ManualRequiredError), ({}, FatalError)],
)
def test_incomplete_result_is_not_updated(
    monkeypatch: pytest.MonkeyPatch, more: dict[str, Any], expected: type[ReelforgeError]
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    fake.more = more
    with pytest.raises(expected):
        notion.NotionRecords().set_status("Publications", KEY, "Review Decision", "APPROVED")
    assert fake.updates == []


@pytest.mark.parametrize(
    ("key", "column", "value"),
    [
        (KEY, "Review Decision", "재처리"),
        (KEY, "Caption", "APPROVED"),
        (KEY, "없는 컬럼", "APPROVED"),
        ({}, "Review Decision", "APPROVED"),
        ({"Review Decision": "PENDING"}, "Review Decision", "APPROVED"),
        ({"Video ID": "video-1"}, "Review Decision", "APPROVED"),
        ({"Video Version": 2}, "Review Decision", "APPROVED"),
        ({"Title": "제목", "Video Version": 2}, "Review Decision", "APPROVED"),
        ({"Video ID": " ", "Video Version": 2}, "Review Decision", "APPROVED"),
        ({"Video ID": "video-1", "Video Version": 0}, "Review Decision", "APPROVED"),
        ({"Video ID": "video-1", "Video Version": "2"}, "Review Decision", "APPROVED"),
    ],
)
def test_undefined_status_or_key_never_reaches_notion(
    monkeypatch: pytest.MonkeyPatch, key: dict[str, str | int], column: str, value: str
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    with pytest.raises(FatalError):
        notion.NotionRecords().set_status("Publications", key, column, value)
    assert fake.queries == fake.updates == []


def _change_status(page_id: str) -> None:
    notion.NotionRecords().set_status(
        "Publications", KEY, "Review Decision", "APPROVED", page_id=page_id
    )


def _record_post(page_id: str) -> None:
    notion.NotionRecords().set_publish_info(KEY, {"Buffer Post ID": "post-1"}, page_id=page_id)


@pytest.mark.parametrize("write", [_change_status, _record_post])
@pytest.mark.parametrize("saved", [{}, {"Review Decision": "APPROVED", "Buffer Post ID": "post-1"}])
@pytest.mark.parametrize(
    "page_id",
    [
        "36ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "https://app.notion.com/p/36ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "",
        "video-1",
        # 아래는 모두 맞는 카드의 ID가 들어 있지만 ID나 Notion 주소의 모양이 아니다
        "garbage26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "26ab1f9f4c5f80b18d3bd10a6b1d2f4e0",
        "26ab1f9f4c5f80b18d3bd10a6b1d2f4e?pvs=204",
        "26ab1f9f4c5f80b18d3bd10a6b1d2f4e\n",
        "https://www.notion.so/26ab1f9f4c5f80b18d3bd10a6b1d2f4e\n",
        "https://www.notion.so/26ab1f9f4c5f80b18d3bd10a6b1d2f4e?pvs=204\n",
        "26ab1f9f4-c5f-80b1-8d3b-d10a6b1d2f4e",
        "26ab1f9f-4c5f80b18d3bd10a6b1d2f4e",
        '["26ab1f9f4c5f80b18d3bd10a6b1d2f4e"]',
        "https://evil.example/26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "http://www.notion.so/26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "https://wwwxnotion.so/26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "https://app.notion.com.evil.example/p/26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "https://app.notion.com@evil.example/p/26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "https://www.notion.so/26ab1f9f4c5f80b18d3bd10a6b1d2f4e/other",
    ],
)
def test_another_card_with_the_same_key_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[str], None],
    saved: dict[str, Any],
    page_id: str,
) -> None:
    fake = FakeNotion(monkeypatch, _row(**saved))
    with pytest.raises(ManualRequiredError, match="다른 행"):
        write(page_id)
    assert fake.updates == []


@pytest.mark.parametrize("write", [_change_status, _record_post])
@pytest.mark.parametrize(
    "page_id",
    [
        "26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "26AB1F9F-4c5f-80b1-8d3b-d10a6b1d2f4e",
        "https://app.notion.com/p/26ab1f9f4c5f80b18d3bd10a6b1d2f4e",
        "https://app.notion.com/p/26ab1f9f4c5f80b18d3bd10a6b1d2f4e?pvs=204",
        "https://www.notion.so/26ab1f9f-4c5f-80b1-8d3b-d10a6b1d2f4e#block",
    ],
)
def test_same_card_is_written_however_its_id_is_shown(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], None], page_id: str
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    write(page_id)
    assert len(fake.updates) == 1


DUE = datetime(2099, 1, 1, 9, 0, tzinfo=timezone(timedelta(hours=9)))
SENT = datetime(2099, 1, 1, 0, 7, 42, tzinfo=UTC)
REEL = "https://www.instagram.com/reel/fake/"
DUE_SAVED = {"date:Scheduled At:start": "2099-01-01T00:00:00+00:00"}
DUE_SENT = DUE_SAVED | {"date:Scheduled At:is_datetime": 1}
SENT_SAVED = {
    "date:Published At:start": "2099-01-01T00:07:42+00:00",
    "date:Published At:is_datetime": 1,
}


def _publish_info(**values: Any) -> None:
    names = {"due": "Scheduled At", "sent": "Published At", "url": "Instagram URL"}
    names["post"] = "Buffer Post ID"
    notion.NotionRecords().set_publish_info(KEY, {names[k]: v for k, v in values.items()})


def test_publish_info_is_added_to_the_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row())
    store: RecordStore = notion.NotionRecords()
    for _ in range(2):
        store.set_publish_info(KEY, {"Scheduled At": DUE, "Buffer Post ID": "post-1"})
    for _ in range(2):
        store.set_publish_info(KEY, {"Published At": SENT, "Instagram URL": REEL})
    assert fake.updates == [
        DUE_SENT | {"Buffer Post ID": "post-1"},
        SENT_SAVED | {"Instagram URL": REEL},
    ]
    assert fake.rows == [_row() | fake.updates[0] | fake.updates[1]]


def test_unknown_publish_time_stays_empty_until_it_is_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeNotion(monkeypatch, _row(**DUE_SAVED, **{"Publish Status": "PUBLISHED"}))
    _publish_info(url=REEL, sent=None)
    assert fake.updates == [{"Instagram URL": REEL}]
    _publish_info(url=REEL, sent=SENT)  # 늦게 온 시각은 빈 칸에만 더한다
    assert fake.updates[1:] == [SENT_SAVED]
    _publish_info(url=None, sent=None)  # 모른다고 이미 적은 값을 지우지 않는다
    assert len(fake.updates) == 2


def test_scheduled_time_changes_when_approved_again(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row(**DUE_SENT))
    _publish_info(due=DUE + timedelta(days=1))
    assert fake.rows[0]["date:Scheduled At:start"] == "2099-01-02T00:00:00+00:00"


@pytest.mark.parametrize(
    ("saved", "values"),
    [
        ({"Buffer Post ID": "post-1"}, {"post": "post-2"}),
        ({"Instagram URL": REEL}, {"url": REEL + "other", "sent": SENT}),
        (SENT_SAVED, {"sent": SENT + timedelta(minutes=1)}),
        # 읽을 수 없는 시각도 이미 적힌 값이다
        ({"date:Published At:start": "2099-01-01"}, {"sent": SENT}),
        ({"Published At": {"start": "2099-01-01"}}, {"sent": SENT}),
    ],
)
def test_recorded_publish_info_is_never_replaced(
    monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any], values: dict[str, Any]
) -> None:
    fake = FakeNotion(monkeypatch, _row(**saved))
    with pytest.raises(ManualRequiredError, match="이미"):
        _publish_info(**values)
    assert fake.updates == []


@pytest.mark.parametrize("before", [{}, {"date:Scheduled At:start": "2098-01-01T00:00:00Z"}])
@pytest.mark.parametrize(
    ("shown", "allowed"),
    [
        ({"Publish Status": "NOT_STARTED"}, True),
        ({"Publish Status": "READY_TO_SCHEDULE"}, True),
        # 게시물 ID를 적지 못했어도 예약이 있을 수 있는 상태다
        ({"Publish Status": "SCHEDULED"}, False),
        ({"Publish Status": "PUBLISHED"}, False),
        ({"Publish Status": "CANCELLED"}, False),
        ({"Publish Status": "FAILED"}, False),
        ({"Publish Status": "UNKNOWN"}, False),
        ({"Publish Status": None}, False),
        ({"Publish Status": ""}, False),
        ({"Publish Status": "모르는 상태"}, False),
        ({"Publish Status": ["NOT_STARTED"]}, False),
        # 상태를 아직 바꾸지 못했어도 게시 기록이 있으면 예약된 것이다
        ({"Buffer Post ID": "post-1"}, False),
        ({"Instagram URL": REEL}, False),
        (SENT_SAVED, False),
    ],
)
def test_scheduled_time_changes_only_when_there_is_surely_no_booking(
    monkeypatch: pytest.MonkeyPatch, before: dict[str, Any], shown: dict[str, Any], allowed: bool
) -> None:
    fake = FakeNotion(monkeypatch, _row(**before, **shown))
    if allowed:
        _publish_info(due=DUE)
        assert fake.updates == [DUE_SENT]
    else:
        with pytest.raises(ManualRequiredError, match="예약"):
            _publish_info(due=DUE)
        assert fake.updates == []
        fake.rows[0] |= DUE_SENT
        _publish_info(due=DUE)  # 이미 같은 시각이면 상태와 관계없이 성공이다
        assert fake.updates == []


def test_row_without_a_status_keeps_its_scheduled_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row())
    del fake.rows[0]["Publish Status"]
    with pytest.raises(ManualRequiredError, match="예약"):
        _publish_info(due=DUE)
    assert fake.updates == []


@pytest.mark.parametrize(
    ("changed", "same"),
    [
        # 게시물 ID만 적는 사이에 다른 실행이 예약 시각을 바꿨다
        ({"date:Scheduled At:start": "2099-01-02T00:00:00Z"}, False),
        ({"url": "https://www.notion.so/36ab1f9f4c5f80b18d3bd10a6b1d2f4e"}, False),
        # 같은 페이지도 주소 모양이 다를 수 있다
        ({"url": "https://app.notion.com/p/26ab1f9f-4c5f-80b1-8d3b-d10a6b1d2f4e?pvs=204"}, True),
    ],
)
def test_change_by_another_run_while_writing_is_not_success(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any], same: bool
) -> None:
    fake = FakeNotion(monkeypatch, _row(url=PAGE_URL, **DUE_SENT))
    fake.shown = changed
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0,))
    if same:
        _publish_info(due=DUE, post="post-1")
    else:
        with pytest.raises(ManualRequiredError, match="쓴"):
            _publish_info(due=DUE, post="post-1")
    assert fake.updates == [{"Buffer Post ID": "post-1"}]


@pytest.mark.parametrize(
    ("shown", "same"),
    [
        ({"date:Scheduled At:start": "2099-01-01T00:00:00.000Z"}, True),
        ({"date:Scheduled At:start": "2099-01-01T09:00:00+09:00"}, True),
        ({"Scheduled At": "2099-01-01T00:00:00Z"}, True),
        ({"date:Scheduled At:start": "2099-01-01T09:00:00"}, False),  # 시간대를 모른다
        ({"date:Scheduled At:start": "2099-01-01"}, False),
        ({"date:Scheduled At:start": "2099-01-01T00:01:00Z"}, False),
        (DUE_SAVED | {"date:Scheduled At:end": "2099-01-02"}, False),
    ],
)
def test_same_moment_is_recognized_only_when_it_is_certain(
    monkeypatch: pytest.MonkeyPatch, shown: dict[str, Any], same: bool
) -> None:
    fake = FakeNotion(monkeypatch, _row(**shown))
    fake.ignore_update = True
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0,))
    if same:
        _publish_info(due=DUE)
    else:
        with pytest.raises(ManualRequiredError, match="확인"):
            _publish_info(due=DUE)
    assert fake.updates == ([] if same else [DUE_SENT])


def test_seconds_dropped_by_notion_are_still_the_same_time(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row(**{"date:Published At:start": "2099-01-01T00:07:00Z"}))
    _publish_info(sent=SENT)
    assert fake.updates == []


@pytest.mark.parametrize(
    ("error", "written", "expected"),
    [
        ("token-fake 502", True, None),  # 답을 잃었지만 다시 읽어 보니 바뀌었다
        ("token-fake 502", False, ManualRequiredError),
        ("token-fake", False, ManualRequiredError),
        ("", False, ManualRequiredError),
        ('{"code":"validation_error","message":"token-fake"}', False, FatalError),
        ('{"code":"rate_limited","message":"token-fake"}', False, RetryableError),
    ],
)
def test_failed_publish_info_is_sorted_by_whether_it_was_written(
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    written: bool,
    expected: type[ReelforgeError] | None,
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    fake.update_error, fake.ignore_update = error, not written
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0, 0))
    if expected is None:
        _publish_info(url=REEL)
    else:
        with pytest.raises(expected) as caught:
            _publish_info(url=REEL)
        assert type(caught.value) is expected and "token-fake" not in str(caught.value)
    assert len(fake.updates) == 1


@pytest.mark.parametrize(("stale", "seen"), [(2, True), (3, False)])
def test_publish_info_that_appears_late_is_looked_up_again(
    monkeypatch: pytest.MonkeyPatch, stale: int, seen: bool
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    fake.stale = stale
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0, 0, 0))
    if seen:
        _publish_info(due=DUE)
    else:
        with pytest.raises(ManualRequiredError):
            _publish_info(due=DUE)
    assert fake.updates == [DUE_SENT]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], FatalError),
        ([_row(), _row()], ManualRequiredError),
        ([_row(**{"Video Version": 1})], FatalError),
    ],
)
def test_publish_info_is_not_written_to_a_wrong_row(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], expected: type[ReelforgeError]
) -> None:
    fake = FakeNotion(monkeypatch, *rows)
    with pytest.raises(expected):
        _publish_info(url=REEL)
    assert fake.updates == []


@pytest.mark.parametrize(
    ("key", "values"),
    [
        (KEY, {}),
        (KEY, {"없는 컬럼": "값"}),
        (KEY, {"없는 컬럼": None}),
        (KEY, {"Caption": "문구"}),
        (KEY, {"Synced At": DUE}),
        (KEY, {"Publish Status": "PUBLISHED"}),
        (KEY, {"Scheduled At": datetime(2099, 1, 1)}),
        (KEY, {"Scheduled At": DUE.date()}),
        (KEY, {"Published At": "2099-01-01T00:00:00Z"}),
        (KEY, {"Instagram URL": "http://www.instagram.com/reel/fake/"}),
        (KEY, {"Instagram URL": DUE}),
        (KEY, {"Buffer Post ID": " "}),
        (KEY, {"Buffer Post ID": 1}),
        ({"Video ID": "video-1"}, {"Scheduled At": DUE}),
        (KEY | {"Title": "제목"}, {"Scheduled At": DUE}),
    ],
)
def test_wrong_publish_info_never_reaches_notion(
    monkeypatch: pytest.MonkeyPatch, key: dict[str, str | int], values: dict[str, Any]
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    with pytest.raises(FatalError):
        notion.NotionRecords().set_publish_info(key, values)
    assert fake.queries == fake.updates == []


def _limit(code: str, wait: Any) -> str:
    return json.dumps(
        {"error": {"code": code, "message": "secret-text", "retry_after_seconds": wait}}
    )


@pytest.mark.parametrize("code", ["usage_limit_reached", "rate_limited"])
@pytest.mark.parametrize(
    ("wait", "expected"),
    [(3540, 3540), (1.2, 2), *((bad, 0) for bad in (None, "3540", -1, True, float("nan")))],
)
def test_query_limit_can_be_retried_after_the_given_wait(
    monkeypatch: pytest.MonkeyPatch, code: str, wait: Any, expected: int
) -> None:
    fake = FakeNotion(monkeypatch, _row())
    fake.query_error = _limit(code, wait)
    with pytest.raises(RetryableError) as caught:
        notion.NotionRecords().find("Publications", KEY)
    assert caught.value.retry_after == expected
    assert "secret-text" not in str(caught.value)


def test_status_refused_by_a_limit_tells_how_long_to_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch, _row())
    fake.update_error, fake.ignore_update = _limit("rate_limited", 5), True
    with pytest.raises(RetryableError) as caught:
        notion.NotionRecords().set_status("Publications", KEY, "Review Decision", "APPROVED")
    assert caught.value.retry_after == 5


def test_missing_row_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeNotion(monkeypatch)
    assert notion.NotionRecords().find("Publications", KEY) is None


NEW: dict[str, Any] = KEY | {
    "Title": "영상",
    "Video Hash": SHA,
    "Drive File ID": "file-1",
    "Video URL": "https://example.com/v",
    "Review Decision": "PENDING",
    "Publish Status": "NOT_STARTED",
    "Storyboard": ["https://example.com/s"],
}


def test_row_is_created_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch)
    store: RecordStore = notion.NotionRecords()
    first = store.create("Publications", NEW)
    assert first["url"] == NEW_URL
    fake.rows[0]["Review Decision"] = "APPROVED"  # 만든 뒤 바뀐 상태는 다른 내용이 아니다
    assert store.create("Publications", NEW)["Review Decision"] == "APPROVED"
    assert fake.created == [NEW]


@pytest.mark.parametrize("column", ["Video Hash", "Drive File ID"])
@pytest.mark.parametrize("value", ["other", None])
def test_existing_row_with_other_content_is_not_reused(
    monkeypatch: pytest.MonkeyPatch, column: str, value: str | None
) -> None:
    fake = FakeNotion(monkeypatch, _row(**(NEW | {column: value})))
    with pytest.raises(ManualRequiredError, match=column):
        notion.NotionRecords().create("Publications", NEW)
    assert fake.created == []


PAGE = "26ab1f9f4c5f80b18d3bd10a6b1d2f4e"
OTHER_PAGE = "36ab1f9f4c5f80b18d3bd10a6b1d2f4e"
CONTENT = {"Title": "제목", "Version": 1, "Drive File ID": "file-1", "Content Hash": SHA}
DRIVE_URL = "https://drive.google.com/file/d/file-1/view?usp=drivesdk"
FIXED: dict[Database, dict[str, Any]] = {
    "Documents": CONTENT
    | {"Document ID": "TIL-1", "Type": "NORMALIZED", "Source Documents": [PAGE, OTHER_PAGE]},
    "Personas": {"Name": "이름", "Persona ID": "p-1", "Drive URL": DRIVE_URL}
    | {name: value for name, value in CONTENT.items() if name != "Title"},
    "Storyboards": CONTENT
    | {"Candidate ID": "c-1", "Run ID": "run-1", "Source TIL": [PAGE], "Persona": [PAGE]},
    "Publications": NEW,
}


@pytest.mark.parametrize(
    ("database", "column"),
    [
        *[("Documents", name) for name in ("Type", "Drive File ID", "Source Documents")],
        *[("Personas", name) for name in ("Drive File ID", "Content Hash", "Drive URL")],
        *[("Storyboards", name) for name in ("Content Hash", "Run ID", "Source TIL", "Persona")],
        *[("Publications", name) for name in ("Video Hash", "Drive File ID", "Storyboard")],
    ],
)
def test_row_without_its_references_never_reaches_notion(
    monkeypatch: pytest.MonkeyPatch, database: Database, column: str
) -> None:
    fake = FakeNotion(monkeypatch)
    values = {name: value for name, value in FIXED[database].items() if name != column}
    with pytest.raises(FatalError, match=column):
        notion.NotionRecords().create(database, values)
    assert fake.queries == fake.created == []


@pytest.mark.parametrize(
    ("database", "change", "wrong"),
    [
        ("Documents", {"Drive URL": DRIVE_URL}, None),
        ("Documents", {"Drive URL": DRIVE_URL.replace("file-1", "file-2")}, "Drive URL"),
        # 콘티의 Drive File ID는 JSON이고 링크는 Markdown이다
        ("Storyboards", {"Drive URL": DRIVE_URL.replace("file-1", "file-2")}, None),
        ("Storyboards", {"Drive URL": "https://example.com/file-1"}, "Drive URL"),
        *[
            (name, {"Content Hash": "bad-hash"}, "Content Hash")
            for name in ("Documents", "Storyboards")
        ],
        ("Publications", {"Video Hash": "bad-hash"}, "Video Hash"),
        ("Documents", {"Previous Version": [PAGE]}, "Previous Version"),
        ("Documents", {"Version": 2, "Previous Version": [PAGE]}, None),
        ("Documents", {"Version": 2}, None),  # 앞 판본을 저장하지 못했을 수 있다
    ],
)
def test_link_and_previous_version_rules(
    database: Database, change: dict[str, Any], wrong: str | None
) -> None:
    values = FIXED[database] | change
    if wrong is None:
        assert notion._create_key(database, values)
        return
    with pytest.raises(FatalError, match=wrong):
        notion._create_key(database, values)


@pytest.mark.parametrize(
    ("database", "changed"),
    [
        ("Documents", {"Type": "RAW"}),
        ("Documents", {"Source Documents": [PAGE]}),
        ("Documents", {"Previous Version": [PAGE]}),  # 요청에는 없는 관계
        ("Personas", {"Drive URL": DRIVE_URL.replace("file-1", "file-2")}),
        ("Personas", {"Previous Version": [PAGE]}),
        ("Storyboards", {"Source TIL": [OTHER_PAGE]}),
        ("Storyboards", {"Persona": [OTHER_PAGE]}),
        ("Storyboards", {"Persona": None}),
        ("Storyboards", {"Run ID": "run-2"}),
        ("Publications", {"Storyboard": [PAGE]}),
    ],
)
def test_existing_row_with_other_references_is_not_reused(
    monkeypatch: pytest.MonkeyPatch, database: Database, changed: dict[str, Any]
) -> None:
    row = {"url": PAGE_URL} | FIXED[database]
    fake = FakeNotion(monkeypatch, row)
    assert notion.NotionRecords().create(database, FIXED[database]) == row
    fake.rows[0] = row | changed
    with pytest.raises(ManualRequiredError, match=next(iter(changed))):
        notion.NotionRecords().create(database, FIXED[database])
    assert fake.created == []


@pytest.mark.parametrize(
    ("shown", "same"),
    [
        (DRIVE_URL, True),
        ("https://drive.google.com/file/d/file-1", True),
        ("https://drive.google.com/file/d/file-1/view?usp=sharing", True),
        ("", True),  # 비어 있으면 다른 파일을 가리키지 않는다
        (None, True),
        (DRIVE_URL.replace("file-1", "file-2"), False),
        ("https://example.com/file-1", False),
        ([DRIVE_URL], False),
    ],
)
def test_existing_document_link_must_point_to_the_same_file(
    monkeypatch: pytest.MonkeyPatch, shown: Any, same: bool
) -> None:
    values = FIXED["Documents"]
    fake = FakeNotion(monkeypatch, {"url": PAGE_URL} | values | {"Drive URL": shown})
    store = notion.NotionRecords()
    assert store.create("Documents", values)["url"] == PAGE_URL  # 링크를 넘기지 않으면 보지 않는다
    if same:
        assert store.create("Documents", values | {"Drive URL": DRIVE_URL})["url"] == PAGE_URL
    else:
        with pytest.raises(ManualRequiredError, match="Drive URL"):
            store.create("Documents", values | {"Drive URL": DRIVE_URL})
    assert fake.created == []


@pytest.mark.parametrize(
    "shown",
    [
        [f"https://app.notion.com/p/{PAGE}", OTHER_PAGE],
        [f"https://www.notion.so/ade-{OTHER_PAGE}?pvs=204", "26AB1F9F-4c5f-80b1-8d3b-d10a6b1d2f4e"],
        json.dumps([f"https://www.notion.so/{PAGE}", OTHER_PAGE]),
    ],
)
def test_same_page_is_recognized_in_any_form(monkeypatch: pytest.MonkeyPatch, shown: Any) -> None:
    values = FIXED["Documents"]
    FakeNotion(monkeypatch, {"url": PAGE_URL} | values | {"Source Documents": shown})
    assert notion.NotionRecords().create("Documents", values)["url"]


@pytest.mark.parametrize(
    ("refusal", "expected"),
    [
        ('{"code":"validation_error","message":"secret-text"}', FatalError),
        ('{"status": 429, "code": "rate_limited"}', RetryableError),
        ('{"error":{"code":"rate_limited","retry_after_seconds":7}}', RetryableError),
        # 조회에만 있다고 안내된 한도라 쓰기에서 오면 결과를 모른다고 본다
        ('{"error":{"code":"usage_limit_reached"}}', ManualRequiredError),
        ('{"code":"internal_server_error","error":{"code":"rate_limited"}}', ManualRequiredError),
        ('{"code":"internal_server_error"}', ManualRequiredError),
        ("rate_limited 429", ManualRequiredError),
        # 안쪽 코드는 요청 전체의 결과가 아니다
        ('{"details":{"code":"rate_limited"},"code":"internal_server_error"}', ManualRequiredError),
        ('{"code":"internal_server_error","details":{"code":"rate_limited"}}', ManualRequiredError),
        ('{"details":{"code":"rate_limited"}}', ManualRequiredError),
        ('[{"code":"rate_limited"}]', ManualRequiredError),
        ('{"code":["rate_limited"]}', ManualRequiredError),
        # 보낸 제목이 오류 문구에 섞여 와도 코드로 읽지 않는다
        (json.dumps({"message": '{"code":"validation_error"}'}), ManualRequiredError),
    ],
)
def test_clear_refusal_can_be_told_from_an_unknown_creation(
    monkeypatch: pytest.MonkeyPatch, refusal: str, expected: type[ReelforgeError]
) -> None:
    fake = FakeNotion(monkeypatch)
    fake.refusal = refusal
    with pytest.raises(expected) as caught:
        notion.NotionRecords().create("Publications", NEW)
    assert type(caught.value) is expected and "secret-text" not in str(caught.value)


def test_lost_answer_is_not_created_again(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch)
    fake.lost = True
    with pytest.raises(ManualRequiredError) as caught:
        notion.NotionRecords().create("Publications", NEW)
    assert "token-fake" not in str(caught.value)
    assert fake.created == [NEW]


@pytest.mark.parametrize(("hidden", "found"), [(2, True), (3, False)])
def test_new_row_that_appears_late_is_looked_up_again(
    monkeypatch: pytest.MonkeyPatch, hidden: int, found: bool
) -> None:
    fake = FakeNotion(monkeypatch)
    fake.hidden = hidden
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0, 0, 0))
    if found:
        assert notion.NotionRecords().create("Publications", NEW)["url"]
    else:
        with pytest.raises(ManualRequiredError, match="쓴 결과"):
            notion.NotionRecords().create("Publications", NEW)
    assert fake.created == [NEW]


def _write(name: str) -> None:
    store = notion.NotionRecords()
    if name == "create":
        store.create("Publications", NEW)
    elif name == "set_status":
        store.set_status("Publications", KEY, "Review Decision", "APPROVED")
    else:
        _publish_info(url=REEL)


def _ready(monkeypatch: pytest.MonkeyPatch, name: str) -> FakeNotion:
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0, 0))
    return FakeNotion(monkeypatch, *([] if name == "create" else [_row(url=PAGE_URL)]))


each_write = pytest.mark.parametrize("name", ["create", "set_status", "set_publish_info"])


@each_write
def test_each_write_uses_one_limited_query(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    fake = _ready(monkeypatch, name)
    _write(name)
    assert len(fake.queries) == len(fake.created) + len(fake.updates) == 1
    assert fake.fetched == ([NEW_ID] if name == "create" else [PAGE_URL] * 2)


@each_write
def test_data_source_changed_while_writing_is_not_used(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    fake = _ready(monkeypatch, name)
    read: list[str] = []

    def changed_after_reading(name: str) -> str:
        read.append(name)
        return "publications-fake" if len(read) == 1 else "other-fake"

    monkeypatch.setattr(notion, "require", changed_after_reading)
    _write(name)
    assert len(read) == len(fake.created) + len(fake.updates) == 1
    assert fake.queries[0]["data_source_url"] == "collection://publications-fake"


@pytest.mark.parametrize("answer", ["token-fake", "[]"])
@pytest.mark.parametrize("written", [True, False])
def test_unreadable_answer_to_a_status_change_is_read_back(
    monkeypatch: pytest.MonkeyPatch, answer: str, written: bool
) -> None:
    fake = _ready(monkeypatch, "set_status")
    fake.update_answer, fake.ignore_update = answer, not written
    if written:
        _write("set_status")
    else:
        with pytest.raises(ManualRequiredError, match="쓴 결과"):
            _write("set_status")
    assert len(fake.updates) == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("token-fake 502", RetryableError),
        ('{"code":"validation_error"}', FatalError),
        ('{"code":"rate_limited"}', RetryableError),
    ],
)
def test_failed_status_change_keeps_its_meaning(
    monkeypatch: pytest.MonkeyPatch, error: str, expected: type[ReelforgeError]
) -> None:
    fake = _ready(monkeypatch, "set_status")
    fake.update_error = error
    with pytest.raises(expected):
        _write("set_status")
    assert fake.fetched == [PAGE_URL]  # 쓰기 전에 읽은 것뿐이다


@each_write
def test_duplicate_rows_are_never_written(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    fake = _ready(monkeypatch, name)
    fake.rows = [_row(), _row(url="https://example.com/q")]
    with pytest.raises(ManualRequiredError, match="여러 개"):
        _write(name)
    assert fake.created == fake.updates == []


@each_write
@pytest.mark.parametrize("code", ["usage_limit_reached", "rate_limited"])
def test_limit_before_writing_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, name: str, code: str
) -> None:
    fake = _ready(monkeypatch, name)
    fake.query_error = _limit(code, 60)
    with pytest.raises(RetryableError) as caught:
        _write(name)
    assert caught.value.retry_after == 60
    assert fake.created == fake.updates == []


@each_write
@pytest.mark.parametrize(
    "error",
    [
        json.dumps({"error": {"code": "usage_limit_reached"}}),
        json.dumps({"error": {"code": "rate_limited", "retry_after_seconds": 5}}),
        json.dumps({"code": "object_not_found"}),
        "token-fake 502",
        "token-fake",
    ],
)
def test_write_that_cannot_be_read_back_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, name: str, error: str
) -> None:
    fake = _ready(monkeypatch, name)
    fake.fetch_error = error
    with pytest.raises(ManualRequiredError, match="쓴 결과") as caught:
        _write(name)
    assert "token-fake" not in str(caught.value)
    assert len(fake.created) + len(fake.updates) == 1


OTHER_URL = "https://www.notion.so/36ab1f9f4c5f80b18d3bd10a6b1d2f4e"


@each_write
@pytest.mark.parametrize(
    "changed",
    [
        {"parent": "collection://other-fake"},  # 컬럼과 키가 같은 다른 DB
        {"shown": {"url": OTHER_URL}},
        {"answer": {"url": OTHER_URL}},
        {"answer": {"url": None}},
        {"edit": lambda text: text.replace(text.split('"')[1], OTHER_URL, 1)},
        {"shown": {"Video ID": "video-2"}},
        {"shown": {"Video Version": 1}},
        {"shown": {"Video Version": None}},
    ],
)
def test_other_page_read_back_is_not_success(
    monkeypatch: pytest.MonkeyPatch, name: str, changed: dict[str, Any]
) -> None:
    fake = _ready(monkeypatch, name)
    vars(fake).update(changed)
    with pytest.raises(ManualRequiredError, match="다른 페이지"):
        _write(name)
    assert len(fake.created) + len(fake.updates) == 1


def _without(start: str, end: str) -> Callable[[str], str]:
    """첫 부분에서 start부터 end까지를 빼고, 본문에 원래 글을 그대로 붙인다."""

    def edit(text: str) -> str:
        before, _, rest = text.partition(start)
        return before + rest.partition(end)[2].replace(
            "<blank-page>", f"<content>\n{text}\n</content>"
        )

    return edit


@each_write
@pytest.mark.parametrize(
    "changed",
    [
        {"answer": {"metadata": {"type": "database"}}},
        {"answer": {"metadata": None}},
        {"answer": {"text": None}},
        {"answer": {"text": "ok"}},
        # 본문에 맞는 태그가 있어도 첫 부분에 없으면 믿지 않는다
        {"edit": _without("<page", ">")},
        {"edit": _without("<ancestor-path>", "</ancestor-path>")},
        {"edit": _without("</ancestor-path>", "\n")},
        {"edit": _without("<parent-data-source", "/>")},
        {"edit": _without("<properties>", "</properties>")},
        {"edit": lambda text: text.replace("</properties>", "")},
        # 데이터 소스가 바로 위 부모가 아니거나 페이지 앞에 모르는 태그가 있다
        {"edit": lambda text: text.replace("<parent-data", '<parent-page url="x"/><parent-data')},
        {"edit": lambda text: "<other/>" + text},
        {"edit": lambda text: text.replace("<properties>\n{", "<properties>\n[{")},
    ],
)
def test_unknown_page_shape_is_not_guessed(
    monkeypatch: pytest.MonkeyPatch, name: str, changed: dict[str, Any]
) -> None:
    fake = _ready(monkeypatch, name)
    vars(fake).update(changed)
    with pytest.raises(ManualRequiredError, match="형식"):
        _write(name)
    assert len(fake.created) + len(fake.updates) == 1


def test_tags_inside_a_value_or_the_body_are_only_text(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ready(monkeypatch, "set_status")
    fake.shown = {"Title": '</properties><parent-data-source url="collection://other-fake"/>'}
    body = '<content>\n<properties>{"Video ID": "x"}</properties>\n</content>'
    fake.edit = lambda text: text.replace("<blank-page>", body)
    fake.early = True
    _write("set_status")
    assert len(fake.updates) == 1


def _use_existing(name: str) -> None:
    """이미 있는 행을 쓰는 모든 경로. same_은 값이 이미 같아 쓰지 않는다."""
    store = notion.NotionRecords()
    if name == "find":
        store.find("Publications", KEY)
    elif name == "create":
        store.create("Publications", NEW)
    elif name.endswith("status"):
        value = "PENDING" if name == "same_status" else "APPROVED"
        store.set_status("Publications", KEY, "Review Decision", value)
    elif name == "same_info":
        _publish_info(url=REEL)
    else:
        _publish_info(url=REEL, post="post-1", due=DUE)


def _existing(monkeypatch: pytest.MonkeyPatch, name: str) -> FakeNotion:
    saved = {"Instagram URL": REEL} if name == "same_info" else {}
    fake = FakeNotion(monkeypatch, _row(**NEW, **saved))
    fake.early = True
    return fake


each_existing = pytest.mark.parametrize(
    "name", ["find", "create", "set_status", "same_status", "set_publish_info", "same_info"]
)


@each_existing
@pytest.mark.parametrize(
    "address",
    [{}, {"url": None}, {"url": ""}, {"url": "https://www.notion.so/new"}]
    + [{"url": json.dumps([PAGE_URL, NEW_URL])}],
)
def test_unidentified_row_is_never_fetched_or_written(
    monkeypatch: pytest.MonkeyPatch, name: str, address: dict[str, Any]
) -> None:
    fake = _existing(monkeypatch, name)
    del fake.rows[0]["url"]
    fake.rows[0].update(address)
    fake.fetch_error = '{"code":"validation_error"}'
    with pytest.raises(ManualRequiredError, match="페이지 ID"):
        _use_existing(name)
    assert not (fake.fetched or fake.created or fake.updates)


@each_existing
@pytest.mark.parametrize("wrong", [{"Video ID": "other"}, {"Video Version": 1}])
def test_wrong_key_is_fatal_even_without_address(
    monkeypatch: pytest.MonkeyPatch, name: str, wrong: dict[str, Any]
) -> None:
    fake = _existing(monkeypatch, name)
    del fake.rows[0]["url"]
    fake.rows[0].update(wrong)
    with pytest.raises(FatalError, match="찾는 행과 다릅니다"):
        _use_existing(name)
    assert not (fake.fetched or fake.created or fake.updates)


@each_existing
def test_existing_row_is_read_directly(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    fake = _existing(monkeypatch, name)
    _use_existing(name)
    writes = int(name.startswith("set_"))
    assert (len(fake.queries), len(fake.updates), fake.created) == (1, writes, [])
    assert fake.fetched == [PAGE_URL] * (1 + writes)


@each_existing
@pytest.mark.parametrize(
    "changed",
    [
        {"parent": "collection://other-fake"},  # 처음부터 다른 DB였거나 조회한 뒤 옮겨졌다
        {"shown": {"url": OTHER_URL}},
        {"answer": {"url": OTHER_URL}},
        {"shown": {"Video ID": "video-2"}},
        {"shown": {"Video Version": 1}},
        {"answer": {"text": "ok"}},
        {"raw": "token-fake"},
    ],
)
def test_other_page_is_never_used_or_written(
    monkeypatch: pytest.MonkeyPatch, name: str, changed: dict[str, Any]
) -> None:
    fake = _existing(monkeypatch, name)
    vars(fake).update(changed)
    with pytest.raises(ManualRequiredError, match="다른 페이지|형식") as caught:
        _use_existing(name)
    assert "쓴" not in str(caught.value) and "token-fake" not in str(caught.value)
    assert fake.created == fake.updates == []
    assert len(fake.queries) == len(fake.fetched) == 1


@each_existing
@pytest.mark.parametrize(
    ("error", "expected", "wait"),
    [
        ('{"error":{"code":"rate_limited","retry_after_seconds":5}}', RetryableError, 5),
        ('{"error":{"code":"usage_limit_reached","retry_after_seconds":60}}', RetryableError, 60),
        ("token-fake 502", RetryableError, 0),
        ('{"code":"object_not_found"}', FatalError, None),
    ],
)
def test_page_that_cannot_be_read_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    error: str,
    expected: type[ReelforgeError],
    wait: int | None,
) -> None:
    fake = _existing(monkeypatch, name)
    fake.fetch_error = error
    with pytest.raises(expected) as caught:
        _use_existing(name)
    assert getattr(caught.value, "retry_after", None) == wait
    assert "쓴" not in str(caught.value) and "token-fake" not in str(caught.value)
    assert fake.created == fake.updates == []


@pytest.mark.parametrize(
    ("name", "shown", "refused"),
    [
        ("create", {"Video Hash": "other"}, True),
        ("set_status", {"Review Decision": "APPROVED"}, False),  # 이미 같은 값이 됐다
        ("set_publish_info", {"Buffer Post ID": "post-2"}, True),
        ("set_publish_info", {"Instagram URL": REEL + "other"}, True),
        ("set_publish_info", SENT_SAVED, True),  # 게시 시각이 있으면 예약 시각을 못 적는다
        ("set_publish_info", {"Publish Status": "SCHEDULED"}, True),
    ],
)
def test_row_changed_after_the_query_is_judged_by_its_latest_values(
    monkeypatch: pytest.MonkeyPatch, name: str, shown: dict[str, Any], refused: bool
) -> None:
    fake = _existing(monkeypatch, name)
    fake.shown = shown
    if refused:
        with pytest.raises(ManualRequiredError):
            _use_existing(name)
    else:
        _use_existing(name)
    assert fake.created == fake.updates == []


@pytest.mark.parametrize(
    "made",
    [{}, {"pages": []}, {"pages": [{"id": None}]}, {"pages": [{"id": NEW_ID}] * 2}, {"pages": "x"}],
)
def test_created_row_without_an_id_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, made: dict[str, Any]
) -> None:
    fake = _ready(monkeypatch, "create")
    fake.made = made
    with pytest.raises(ManualRequiredError, match="ID"):
        _write("create")
    assert len(fake.created) == 1


def test_created_row_with_other_content_needs_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _ready(monkeypatch, "create")
    fake.shown = {"Video Hash": "other"}
    with pytest.raises(ManualRequiredError, match="Video Hash"):
        _write("create")


@pytest.mark.parametrize(
    "changed",
    [
        {"없는 컬럼": "값"},
        {"Title": " "},
        {"Title": None},
        {"Video ID": ""},
        {"Video Version": "2"},
        {"Video Version": True},
        {"Video URL": "javascript:alert(1)"},
        {"Review Decision": "재처리"},
        {"Channel": "선택지를 정하지 않은 컬럼"},
        {"Reviewed By": "사람"},
        {"Scheduled At": "2099-01-01"},
        {"Created At": "2099-01-01"},
        {"Storyboard": "https://example.com/s"},
        {"Storyboard": []},
        {"Storyboard": [None]},
    ],
)
def test_wrong_values_never_reach_notion(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    fake = FakeNotion(monkeypatch)
    with pytest.raises(FatalError):
        notion.NotionRecords().create("Publications", NEW | changed)
    assert fake.queries == fake.created == []


def test_row_without_a_title_is_not_created(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeNotion(monkeypatch)
    with pytest.raises(FatalError, match="제목"):
        notion.NotionRecords().create("Publications", KEY)
    assert fake.queries == []


@pytest.mark.parametrize("score", [87, 87.5])
def test_number_columns_take_only_finite_numbers(score: float) -> None:
    assert notion._fits("number", score)
    assert not notion._fits("number", float("nan"))
    assert not notion._fits("number", str(score))


class FakeBuffer:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.posts: list[dict[str, Any]] = []
        self.created = 0
        self.uploaded: list[bytes] = []
        self.fail = ""  # "lost": 예약 뒤 응답을 잃음, "refused": 예약되지 않음, "no id"
        self.others: list[dict[str, Any]] = []  # 내 요청과 동시에 다른 실행이 만든 예약
        self.hang = False
        self.list_fails_after_create = False
        self.asset_id: Any = "asset"
        self.post_id: Any = "post-1"
        self.more = False
        self.upload_url = "https://uploads.buffer.com/secret-fake"
        self.upload_reply = httpx.Response(200, json={"id": "asset", "status": "ready"})
        server = FastMCP("fake-buffer")
        monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel-fake")
        self.channel: dict[str, Any] = {
            "id": "channel-fake",
            "organizationId": "organization-fake",
            "service": "instagram",
            "type": "business",
            "isDisconnected": False,
            "isLocked": False,
        }
        self.after_upload: dict[str, Any] = {}

        @server.tool()
        def get_channel(channelId: str) -> str:
            assert channelId == "channel-fake"
            return json.dumps(self.channel | (self.after_upload if self.uploaded else {}))

        @server.tool()
        def list_posts(
            organizationId: str, channelIds: list[str], dueAt: dict[str, str], first: int
        ) -> str:
            if self.created and self.list_fails_after_create:
                raise ToolError("key-fake 503")
            return json.dumps(
                {
                    "edges": [{"node": post} for post in self.posts],
                    "pageInfo": {"hasNextPage": self.more},
                }
            )

        @server.tool()
        def upload_asset(organizationId: str, file: dict[str, Any]) -> str:
            assert file == {"name": "clip.mp4", "size": len(VIDEO)}
            return json.dumps({"id": self.asset_id, "upload": {"url": self.upload_url}})

        @server.tool()
        async def create_post(
            channelId: str,
            schedulingType: str,
            mode: str,
            dueAt: str,
            text: str,
            assets: list[dict[str, Any]],
            metadata: dict[str, Any],
        ) -> str:
            self.created += 1
            self.posts += [{"text": text, "dueAt": dueAt} | other for other in self.others]
            assert (schedulingType, mode) == ("automatic", "customScheduled")
            assert assets == [{"video": {"id": "asset"}}]
            assert metadata["instagram"]["type"] == "reel"
            if self.fail != "refused":
                self.posts.append(
                    {
                        "id": self.post_id,
                        "text": text,
                        "dueAt": dueAt,
                        "status": "scheduled",
                        "assets": [{"id": "asset"}],
                    }
                )
            if self.hang:
                await asyncio.sleep(5)
            if self.fail in ("lost", "refused"):
                raise ToolError("key-fake 429")
            return json.dumps({} if self.fail == "no id" else {"id": self.post_id})

        @server.tool()
        def get_post(postId: str) -> str:
            return json.dumps(self.posts[0])

        def put(request: httpx.Request) -> httpx.Response:
            self.uploaded.append(request.content)
            return self.upload_reply

        monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "organization-fake")
        monkeypatch.setattr(buffer, "connect", lambda: Client(server))
        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(put))
        monkeypatch.setattr("adapters.buffer.httpx.AsyncClient", client)


def _schedule(video: Path, when: datetime | None = None) -> str:
    publisher: Publisher = buffer.BufferPublisher()
    when = when or datetime(2999, 1, 1, 9, tzinfo=UTC)
    return publisher.schedule(video, SHA, "문구", "channel-fake", when)


@pytest.mark.parametrize(
    "change",
    [{"isLocked": True}, {"isDisconnected": True}, {"id": "other"}, {"organizationId": "other"}],
)
@pytest.mark.parametrize("after_upload", [False, True])
def test_channel_change_stops_post(
    monkeypatch: pytest.MonkeyPatch, video: Path, change: dict[str, Any], after_upload: bool
) -> None:
    fake = FakeBuffer(monkeypatch)
    if after_upload:
        fake.after_upload = change
    else:
        fake.channel.update(change)
    with pytest.raises(FatalError):
        _schedule(video)
    assert len(fake.uploaded) == int(after_upload)
    assert fake.created == 0


def test_config_change_requires_new_approval(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeBuffer(monkeypatch)
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "changed")
    with pytest.raises(FatalError, match="다시 승인"):
        _schedule(video)
    assert fake.uploaded == []
    assert fake.created == 0


def test_approved_video_is_scheduled(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeBuffer(monkeypatch)
    assert _schedule(video) == "post-1"
    assert fake.uploaded == [VIDEO]
    assert fake.posts[0]["dueAt"] == "2999-01-01T09:00:00Z"


@pytest.mark.parametrize("fail", ["lost", "no id"])
def test_lost_answer_is_looked_up_not_resent(
    monkeypatch: pytest.MonkeyPatch, video: Path, fail: str
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.fail = fail
    assert _schedule(video) == "post-1"
    assert fake.created == 1


@pytest.mark.parametrize("bad", BAD_IDS)
def test_bad_asset_id_is_never_scheduled(
    monkeypatch: pytest.MonkeyPatch, video: Path, bad: Any
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.asset_id = bad
    with pytest.raises(FatalError, match="자산 ID"):
        _schedule(video)
    assert fake.uploaded == [] and fake.created == 0


@pytest.mark.parametrize("bad", BAD_IDS)
@pytest.mark.parametrize("fail", ["", "lost"])
def test_bad_post_id_is_not_success(
    monkeypatch: pytest.MonkeyPatch, video: Path, bad: Any, fail: str
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.post_id, fake.fail = bad, fail
    with pytest.raises(ManualRequiredError, match="자산 ID: asset$"):
        _schedule(video)
    # 다시 불러도 이미 있는 예약으로 보고 멈춘다
    with pytest.raises(ManualRequiredError, match="게시물 ID를 알 수 없습니다"):
        _schedule(video)
    assert fake.created == 1


def test_bad_id_in_answer_is_recovered_by_lookup(
    monkeypatch: pytest.MonkeyPatch, video: Path
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.post_id, fake.fail = "", "refused"
    fake.others = [{"id": "post-real", "assets": [{"id": "asset"}]}]
    assert _schedule(video) == "post-real"


def test_incomplete_post_list_is_not_scheduled(
    monkeypatch: pytest.MonkeyPatch, video: Path
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.more = True
    with pytest.raises(ManualRequiredError):
        _schedule(video)
    assert fake.uploaded == [] and fake.created == 0


@pytest.mark.parametrize("asset_id", ["asset-other", None])
def test_post_from_another_run_is_not_mine(
    monkeypatch: pytest.MonkeyPatch, video: Path, asset_id: str | None
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.others = [{"id": "post-other", "assets": [{"id": asset_id}]}]
    fake.fail = "refused"
    with pytest.raises(ManualRequiredError, match="영상 자산 ID: asset$"):
        _schedule(video)
    assert fake.created == 1


def test_mine_is_found_next_to_another_run(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.others = [{"id": "post-other", "assets": [{"id": "asset-other"}]}]
    fake.fail = "lost"
    assert _schedule(video) == "post-1"


@pytest.mark.parametrize(("fail", "list_fails"), [("refused", False), ("lost", True)])
def test_unknown_schedule_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, video: Path, fail: str, list_fails: bool
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.fail, fake.list_fails_after_create = fail, list_fails
    with pytest.raises(ManualRequiredError) as caught:
        _schedule(video)
    assert fake.created == 1
    assert "key-fake" not in str(caught.value)


def test_timeout_after_sending_is_not_retryable(
    monkeypatch: pytest.MonkeyPatch, video: Path
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.hang, fake.list_fails_after_create = True, True

    async def quick(*args: Any, **options: Any) -> dict[str, Any]:
        options["timeout"] = 0.3
        return await mcp_call.call(*args, **options)

    monkeypatch.setattr(buffer, "call", quick)
    with pytest.raises(ManualRequiredError):
        _schedule(video)
    assert fake.created == 1


def test_existing_schedule_is_not_duplicated(monkeypatch: pytest.MonkeyPatch, video: Path) -> None:
    fake = FakeBuffer(monkeypatch)
    _schedule(video)
    with pytest.raises(ManualRequiredError, match="post-1"):
        _schedule(video)
    assert fake.created == 1


def test_changed_video_or_bad_time_is_not_scheduled(
    monkeypatch: pytest.MonkeyPatch, video: Path
) -> None:
    fake = FakeBuffer(monkeypatch)
    for when in (datetime(2999, 1, 1), datetime.now(UTC) - timedelta(minutes=1)):
        with pytest.raises(FatalError, match="시각"):
            _schedule(video, when)
    video.write_bytes(b"changed")
    with pytest.raises(FatalError, match="승인"):
        _schedule(video)
    assert fake.uploaded == [] and fake.created == 0


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (httpx.Response(500), RetryableError),
        (httpx.Response(429), RetryableError),
        (httpx.Response(403), FatalError),
        (httpx.Response(200, json={"status": "processing"}), RetryableError),
    ],
)
def test_failed_upload_creates_no_post(
    monkeypatch: pytest.MonkeyPatch,
    video: Path,
    reply: httpx.Response,
    expected: type[ReelforgeError],
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.upload_reply = reply
    with pytest.raises(expected) as caught:
        _schedule(video)
    assert "secret-fake" not in str(caught.value)
    assert fake.created == 0


@pytest.mark.parametrize(
    "url", ["https://example.com/x", "http://uploads.buffer.com/x", "https://uploads.buffer.com.x"]
)
def test_video_goes_only_to_buffer(monkeypatch: pytest.MonkeyPatch, video: Path, url: str) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.upload_url = url
    with pytest.raises(FatalError, match="주소"):
        _schedule(video)
    assert fake.uploaded == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("scheduled", PostResult("SCHEDULED", None)),
        ("sending", PostResult("SCHEDULED", None)),
        ("sent", PostResult("PUBLISHED", "https://example.com/reel")),
        ("error", PostResult("FAILED", None)),
        ("needs_approval", PostResult("UNKNOWN", None)),
    ],
)
def test_post_result(monkeypatch: pytest.MonkeyPatch, status: str, expected: PostResult) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.posts = [{"id": "post-1", "status": status, "externalLink": "https://example.com/reel"}]
    assert buffer.BufferPublisher().result("post-1") == expected


@pytest.mark.parametrize("post_id", ["post-2", None])
def test_result_of_another_post_needs_a_person(
    monkeypatch: pytest.MonkeyPatch, post_id: str | None
) -> None:
    fake = FakeBuffer(monkeypatch)
    fake.posts = [{"id": post_id, "status": "sent"}]
    with pytest.raises(ManualRequiredError, match="다른 게시물"):
        buffer.BufferPublisher().result("post-1")


@pytest.mark.parametrize(
    ("sent_at", "expected"),
    [
        # 10시 예약이 7분 늦게 게시됐다
        ("2026-12-27T10:07:30.000Z", datetime(2026, 12, 27, 10, 7, 30, tzinfo=UTC)),
        ("2026-12-27T19:07:30+09:00", datetime(2026, 12, 27, 10, 7, 30, tzinfo=UTC)),
        *((bad, None) for bad in (None, "", "soon", 1, "2026-12-27T10:07:30")),
        ("0001-01-01T00:00:00+09:00", None),
    ],
)
def test_published_time_is_never_filled_with_another_time(
    monkeypatch: pytest.MonkeyPatch, sent_at: Any, expected: datetime | None
) -> None:
    fake = FakeBuffer(monkeypatch)
    post = {"id": "post-1", "dueAt": "2026-12-27T10:00:00.000Z", "sentAt": sent_at}
    fake.posts = [post | {"status": "sent"}]
    result = buffer.BufferPublisher().result("post-1")
    assert (result.status, result.published_at) == ("PUBLISHED", expected)
    fake.posts = [post | {"status": "scheduled"}]
    assert buffer.BufferPublisher().result("post-1").published_at is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [("key-fake 429", RetryableError), ("503 unavailable", RetryableError), ("없음", FatalError)],
)
def test_refusal_is_sorted_without_server_text(text: str, expected: type[ReelforgeError]) -> None:
    server = FastMCP("fake")

    @server.tool()
    def read() -> None:
        raise ToolError(text)

    with pytest.raises(expected) as caught:
        mcp_call.run(lambda: Client(server), lambda client: mcp_call.call(client, "read", {}))
    assert text not in str(caught.value)


def test_refusal_code_is_read_from_structured_content() -> None:
    server = FastMCP("fake")

    @server.tool()
    def read() -> ToolResult:
        body = {"error": {"code": "usage_limit_reached", "retry_after_seconds": 9}}
        return ToolResult(content="한도를 다 썼습니다", structured_content=body, is_error=True)

    refusals: dict[str, type[ReelforgeError]] = {"usage_limit_reached": RetryableError}
    with pytest.raises(RetryableError) as caught:
        mcp_call.run(
            lambda: Client(server),
            lambda client: mcp_call.call(client, "read", {}, refusals=refusals),
        )
    assert caught.value.retry_after == 9


def test_connection_failure_is_retryable_but_later_surprise_is_not() -> None:
    down: Any = Client("http://127.0.0.1:1/mcp")
    with pytest.raises(RetryableError):
        mcp_call.run(lambda: down, lambda client: mcp_call.call(client, "read", {}))

    async def broken(client: Any) -> None:
        raise KeyError("응답을 처리하다 난 오류")

    with pytest.raises(ManualRequiredError):
        mcp_call.run(lambda: Client(FastMCP("fake")), broken)


def test_works_inside_async_code(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeNotion(monkeypatch, _row())

    async def node() -> dict[str, Any] | None:
        return notion.NotionRecords().find("Publications", KEY)

    assert asyncio.run(node()) is not None


def test_notion_connects_one_at_a_time_even_after_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeNotion(monkeypatch)
    steps: list[str] = []

    @asynccontextmanager
    async def connect() -> AsyncIterator[object]:
        steps.append("연결")
        await asyncio.sleep(0.05)
        try:
            yield object()  # 도구를 부를 수 없어 모든 호출이 실패한다
        finally:
            await asyncio.sleep(0.05)
            steps.append("닫기")

    monkeypatch.setattr(notion, "connect", connect)
    store = notion.NotionRecords()
    with ThreadPoolExecutor(4) as pool:
        calls: list[Future[Any]] = [
            pool.submit(store.find, "Publications", KEY),
            pool.submit(store.create, "Publications", NEW),
            pool.submit(store.set_status, "Publications", KEY, "Review Decision", "APPROVED"),
            pool.submit(store.set_publish_info, KEY, {"Buffer Post ID": "post-1"}),
        ]
    assert [type(call.exception()) for call in calls] == [RetryableError] * 4
    assert steps == ["연결", "닫기"] * 4


def test_unescapes_notion_colons_and_underscores_in_document_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notion이 `SRC::upload::S03`을 `SRC:\\:upload\\::S03`처럼 돌려줘도 원문으로 읽는다."""
    raw_row = {
        "url": PAGE_URL,
        "Title": r"\[시험\] 제목",
        "Document ID": r"SRC:\:upload\::S03",
        "Version": 1,
        "Type": "RAW",
        "Drive File ID": r"file\_1\_a",
        "Content Hash": SHA,
    }
    FakeNotion(monkeypatch, raw_row, source="documents-fake")
    store = notion.NotionRecords()
    key: dict[str, str | int] = {"Document ID": "SRC::upload::S03", "Version": 1}

    found = store.find("Documents", key)
    assert found is not None
    assert found["Document ID"] == "SRC::upload::S03"
    assert found["Drive File ID"] == "file_1_a"
    assert found["Title"] == "[시험] 제목"

    reused = store.create(
        "Documents",
        {
            "Title": "[시험] 제목",
            "Document ID": "SRC::upload::S03",
            "Version": 1,
            "Type": "RAW",
            "Drive File ID": "file_1_a",
            "Content Hash": SHA,
        },
    )
    assert reused["url"] == PAGE_URL
    assert store.read("Documents", key, PAGE_URL)["Document ID"] == "SRC::upload::S03"
