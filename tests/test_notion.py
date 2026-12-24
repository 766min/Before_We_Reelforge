import asyncio
import stat
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.shared.auth import OAuthToken

from adapters import notion
from common.exceptions import FatalError, RetryableError


@pytest.fixture(autouse=True)
def notion_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NOTION_TOKEN_DIR", str(tmp_path / "notion"))
    for name in notion.DATA_SOURCES:
        monkeypatch.setenv(name, name.lower())


def _fake_notion(monkeypatch: pytest.MonkeyPatch, refused: str = "") -> list[str]:
    """조회 도구만 둔다. 확인 코드가 다른 도구를 부르면 실패한다."""
    fetched = []
    server = FastMCP("fake-notion")

    @server.tool(name="notion-fetch")
    def fetch(id: str) -> str:
        if refused and refused in id:
            raise ToolError("token-fake 권한 없음")
        fetched.append(id)
        return "ok"

    monkeypatch.setattr(notion, "connect", lambda login: Client(server))
    return fetched


def test_reads_all_four_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = _fake_notion(monkeypatch)
    asyncio.run(notion.check())
    assert fetched == [f"collection://{name.lower()}" for name in notion.DATA_SOURCES]


def test_refused_database_is_named_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_notion(monkeypatch, refused="storyboards")
    with pytest.raises(FatalError) as caught:
        asyncio.run(notion.check())
    assert "NOTION_STORYBOARDS_DATA_SOURCE_ID" in str(caught.value)
    assert "token-fake" not in str(caught.value)


def test_missing_id_stops_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = _fake_notion(monkeypatch)
    monkeypatch.setenv(notion.DATA_SOURCES[-1], "")
    with pytest.raises(FatalError):
        asyncio.run(notion.check())
    assert not fetched


def test_server_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTION_MCP_URL", "http://127.0.0.1:1/mcp")
    with pytest.raises(RetryableError):
        asyncio.run(notion.check())


def test_saved_login_never_opens_browser() -> None:
    auth: Any = notion.connect().transport.auth
    with pytest.raises(FatalError, match="로그인"):
        asyncio.run(auth.redirect_handler("https://example.com"))


def test_login_is_kept_for_the_next_run() -> None:
    def storage() -> Any:
        auth: Any = notion.connect().transport.auth
        return auth.token_storage_adapter

    asyncio.run(storage().set_tokens(OAuthToken(access_token="token-fake", expires_in=60)))
    assert asyncio.run(storage().get_tokens()).access_token == "token-fake"


def test_token_folder_is_private(tmp_path: Path) -> None:
    notion.connect()
    assert stat.S_IMODE((tmp_path / "notion").stat().st_mode) == 0o700
