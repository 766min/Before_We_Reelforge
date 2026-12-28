import asyncio
import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials

from adapters import drive
from common.exceptions import FatalError, ReelforgeError, RetryableError


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "token.json"
    saved = {
        "token": "old-fake",
        "refresh_token": "refresh-fake",
        "client_id": "id-fake",
        "client_secret": "secret-fake",
        "expiry": "2020-01-01T00:00:00Z",
    }
    path.write_text(json.dumps(saved), encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("DRIVE_TOKEN_PATH", str(path))
    monkeypatch.setenv("DRIVE_ROOT_FOLDER_ID", "root-fake")
    return path


def test_expired_token_is_refreshed_and_saved(monkeypatch: pytest.MonkeyPatch, token: Path) -> None:
    def refresh(self: Credentials, request: object) -> None:
        self.token = "new-fake"

    monkeypatch.setattr(Credentials, "refresh", refresh)
    assert drive.access_token() == "new-fake"
    assert json.loads(token.read_text(encoding="utf-8"))["token"] == "new-fake"


@pytest.mark.parametrize("target", ["file", "folder"])
def test_valid_token_others_can_open_is_not_used(
    monkeypatch: pytest.MonkeyPatch, token: Path, target: str
) -> None:
    saved = json.loads(token.read_text(encoding="utf-8")) | {"expiry": "2999-01-01T00:00:00Z"}
    token.write_text(json.dumps(saved), encoding="utf-8")
    assert drive.access_token() == "old-fake"  # 권한만 좁으면 그대로 쓰는 유효한 토큰이다

    shared = token if target == "file" else token.parent
    if sys.platform == "win32":
        # S-1-1-0은 Everyone이다
        subprocess.run(["icacls", str(shared), "/grant", "*S-1-1-0:R"], check=True)  # noqa: S603, S607
    else:
        shared.chmod(0o644 if target == "file" else 0o777)

    def used(*_: object, **__: object) -> None:
        pytest.fail("안전하지 않은 토큰으로 연결을 시작했다")

    monkeypatch.setattr(Credentials, "from_authorized_user_file", used)
    monkeypatch.setattr(drive, "Client", used)
    with pytest.raises(FatalError, match="다른 사용자") as caught:
        asyncio.run(drive.check())
    assert "old-fake" not in str(caught.value)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 test_private_folder에서 본다")
def test_saved_token_is_private(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "token.json"
    drive._save(path, Credentials("fake"))  # type: ignore[no-untyped-call]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    drive._save(path, Credentials("new-fake"))  # type: ignore[no-untyped-call]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == "new-fake"


@pytest.mark.parametrize(
    ("error", "expected"),
    [(RefreshError, FatalError), (TransportError, RetryableError)],
)
def test_refresh_failure_hides_token(
    monkeypatch: pytest.MonkeyPatch,
    token: Path,
    error: type[Exception],
    expected: type[ReelforgeError],
) -> None:
    def refresh(self: Credentials, request: object) -> None:
        raise error("refresh-fake")

    monkeypatch.setattr(Credentials, "refresh", refresh)
    with pytest.raises(expected) as caught:
        drive.access_token()
    assert "refresh-fake" not in str(caught.value)


def test_missing_token_does_not_open_browser(token: Path) -> None:
    token.unlink()
    with pytest.raises(FatalError):
        drive.access_token()


def test_failed_save_keeps_old_token(monkeypatch: pytest.MonkeyPatch, token: Path) -> None:
    before = token.read_bytes()

    def fail(*_: object) -> None:
        raise OSError

    monkeypatch.setattr("adapters.drive.os.replace", fail)
    with pytest.raises(OSError):
        drive._save(token, Credentials("fake"))  # type: ignore[no-untyped-call]
    assert token.read_bytes() == before
    assert list(token.parent.iterdir()) == [token]


def test_token_goes_only_to_google(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRIVE_MCP_URL", "https://example.com/mcp")
    monkeypatch.setattr(drive, "access_token", lambda: "fake")
    transport: Any = drive.connect().transport
    assert transport.url == "https://drivemcp.googleapis.com/mcp/v1"


def _fake_drive(monkeypatch: pytest.MonkeyPatch, files: list[dict[str, str]]) -> list[str]:
    queries = []
    server = FastMCP("fake-drive")

    @server.tool()
    def search_files(query: str) -> dict[str, Any]:
        queries.append(query)
        return {"files": files}

    monkeypatch.setattr(drive, "connect", lambda: Client(server))
    return queries


def test_check_reads_only_the_root_folder(monkeypatch: pytest.MonkeyPatch, token: Path) -> None:
    queries = _fake_drive(monkeypatch, [{"id": "a"}, {"id": "b"}])
    assert asyncio.run(drive.check()) == 2
    assert queries == ["parentId = 'root-fake'"]


def test_empty_folder_is_not_success(monkeypatch: pytest.MonkeyPatch, token: Path) -> None:
    _fake_drive(monkeypatch, [])
    with pytest.raises(FatalError):
        asyncio.run(drive.check())
