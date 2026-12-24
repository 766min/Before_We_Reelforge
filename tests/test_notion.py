import asyncio
import json
import stat
import sys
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


def _schema(name: str) -> dict[str, Any]:
    """COLUMNS를 실제 notion-fetch 응답과 같은 모양으로 만든다."""
    schema: dict[str, Any] = {}
    for column, spec in notion.COLUMNS[name].items():
        kind, *values = spec.split()
        schema[column] = {"name": column, "type": kind}
        options = [{"name": value} for value in values]
        if kind == "relation":
            schema[column]["dataSourceUrl"] = f"collection://{values[0].lower()}"
        elif kind == "status":
            schema[column]["groups"] = {"to_do": options[:1], "complete": options[1:]}
        elif kind in ("select", "multi_select"):
            schema[column]["options"] = options
    return schema


def _response(schema: dict[str, Any]) -> dict[str, Any]:
    state = json.dumps({"schema": schema})
    return {"text": f"<data-source-state>\n{state}\n</data-source-state>"}


def _fake_notion(
    monkeypatch: pytest.MonkeyPatch, refused: str = "", changed: dict[str, Any] | None = None
) -> list[str]:
    """조회 도구만 둔다. 확인 코드가 다른 도구를 부르면 실패한다."""
    fetched = []
    server = FastMCP("fake-notion")

    @server.tool(name="notion-fetch")
    def fetch(id: str) -> dict[str, Any]:
        if refused and refused in id:
            raise ToolError("token-fake 권한 없음")
        fetched.append(id)
        name = id.removeprefix("collection://").upper()
        return (changed or {}).get(name) or _response(_schema(name))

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


def test_same_id_twice_stops_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched = _fake_notion(monkeypatch)
    monkeypatch.setenv(notion.DATA_SOURCES[0], "ab-cd")
    monkeypatch.setenv(notion.DATA_SOURCES[1], "ABCD")
    with pytest.raises(FatalError, match="서로 같습니다"):
        asyncio.run(notion.check())
    assert not fetched


@pytest.mark.parametrize(
    ("column", "change"),
    [
        ("Run ID", None),
        ("Run ID", {"type": "number"}),
        ("Verdict", {"options": [{"name": "PASS"}]}),
        ("Mode", {"options": [{"name": "pilot"}, {"name": "extra"}]}),
        ("Persona", {"dataSourceUrl": "collection://notion_documents_data_source_id"}),
        ("Persona", {"dataSourceUrl": "collection://elsewhere"}),
    ],
)
def test_column_that_differs_is_named(
    monkeypatch: pytest.MonkeyPatch, column: str, change: dict[str, Any] | None
) -> None:
    name = "NOTION_STORYBOARDS_DATA_SOURCE_ID"
    schema = _schema(name)
    if change is None:
        del schema[column]
    else:
        schema[column] |= change
    _fake_notion(monkeypatch, changed={name: _response(schema)})
    with pytest.raises(FatalError, match=f"{name}.*: {column}$"):
        asyncio.run(notion.check())


def test_undecided_options_and_extra_columns_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "NOTION_DOCUMENTS_DATA_SOURCE_ID"
    schema = _schema(name)
    schema["Category"]["options"] = [{"name": "backend"}]
    schema["메모"] = {"name": "메모", "type": "text"}
    _fake_notion(monkeypatch, changed={name: _response(schema)})
    asyncio.run(notion.check())


@pytest.mark.parametrize("response", [{"text": "ok"}, {"other": "ok"}, _response([])])  # type: ignore[arg-type]
def test_unreadable_response_is_not_success(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]
) -> None:
    _fake_notion(monkeypatch, changed={notion.DATA_SOURCES[0]: response})
    with pytest.raises(FatalError, match="확인하지 못했습니다"):
        asyncio.run(notion.check())


def test_token_goes_only_to_notion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTION_MCP_URL", "https://example.com/mcp")
    transport: Any = notion.connect().transport
    assert transport.url == "https://mcp.notion.com/mcp"


def test_server_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notion, "URL", "http://127.0.0.1:1/mcp")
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


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 test_private_folder에서 본다")
def test_token_folder_is_private(tmp_path: Path) -> None:
    notion.connect()
    assert stat.S_IMODE((tmp_path / "notion").stat().st_mode) == 0o700
