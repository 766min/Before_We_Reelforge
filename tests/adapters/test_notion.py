import asyncio
import copy
import json
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from adapters import notion
from common.exceptions import FatalError, RetryableError

# 2026-12-24에 실제 DB에서 받은 응답이다. 기대값이 코드를 따라 바뀌지 않게 COLUMNS로 만들지 않는다
SAVED = json.loads((Path(__file__).parents[1] / "fixtures/notion_schema.json").read_text("utf-8"))


@pytest.fixture(autouse=True)
def notion_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("NOTION_MCP_MODE", raising=False)
    monkeypatch.delenv("NOTION_LOCAL_MCP_URL", raising=False)
    monkeypatch.setenv("NOTION_TOKEN_DIR", str(tmp_path / "notion"))
    for name in notion.DATA_SOURCES:
        monkeypatch.setenv(name, name.lower())


def _schema(name: str) -> dict[str, Any]:
    schema: dict[str, Any] = copy.deepcopy(SAVED[name]["schema"])
    return schema


def _response(name: str, schema: Any) -> dict[str, Any]:
    state = json.dumps({"schema": schema, "url": f"collection://{name.lower()}"})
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
        return (changed or {}).get(name) or _response(name, _schema(name))

    monkeypatch.setattr(notion, "connect", lambda login: Client(server))
    return fetched


def test_columns_match_saved_schema() -> None:
    ids = {name: name.lower() for name in SAVED}
    saved = {
        name: notion._read_columns(json.dumps(_response(name, _schema(name))), name, ids)
        for name in SAVED
    }
    assert saved == {
        name: {column: set(spec.split()) for column, spec in columns.items()}
        for name, columns in notion.COLUMNS.items()
    }


def test_answer_from_another_database_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    name, other = notion.DATA_SOURCES[:2]
    _fake_notion(monkeypatch, changed={name: _response(other, _schema(name))})
    with pytest.raises(FatalError, match="다른 DB가 응답"):
        asyncio.run(notion.check())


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
    _fake_notion(monkeypatch, changed={name: _response(name, schema)})
    with pytest.raises(FatalError, match=f"{name}.*: {column}$"):
        asyncio.run(notion.check())


def test_undecided_options_and_extra_columns_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "NOTION_DOCUMENTS_DATA_SOURCE_ID"
    schema = _schema(name)
    schema["Category"]["options"] = [{"name": "backend"}]
    schema["메모"] = {"name": "메모", "type": "text"}
    _fake_notion(monkeypatch, changed={name: _response(name, schema)})
    asyncio.run(notion.check())


@pytest.mark.parametrize(
    "response", [{"text": "ok"}, {"other": "ok"}, _response(notion.DATA_SOURCES[0], [])]
)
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


def test_expired_login_is_refreshed_once_by_concurrent_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """갱신할 때마다 토큰을 바꾸는 가짜 서버에 실제 로그인 코드로 동시에 연결한다."""
    server = FastMCP("fake-notion")
    sent: list[str] = []  # 서버가 받은 갱신 토큰

    @server.tool(name="notion-query-data-sources")
    def query(data: dict[str, Any]) -> dict[str, Any]:
        return {"results": [], "has_more": False}

    @server.custom_route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])
    async def resource(request: Request) -> Response:
        return JSONResponse({"resource": f"{url}/mcp", "authorization_servers": [url]})

    @server.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
    async def metadata(request: Request) -> Response:
        return JSONResponse(
            {
                "issuer": url,
                "authorization_endpoint": f"{url}/authorize",
                "token_endpoint": f"{url}/token",
                "response_types_supported": ["code"],
            }
        )

    @server.custom_route("/token", methods=["POST"])
    async def token(request: Request) -> Response:
        old = str((await request.form())["refresh_token"])
        reused = old in sent
        sent.append(old)
        await asyncio.sleep(0.3)  # 그사이 다른 연결이 저장된 옛 토큰을 읽을 수 있다
        if reused:
            return JSONResponse({"error": "invalid_grant"}, 400)
        new = {"access_token": "access-new", "refresh_token": "refresh-new"}
        return JSONResponse(new | {"token_type": "Bearer", "expires_in": 3600})

    mcp = server.http_app(stateless_http=True)

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope.get("path") == "/mcp":
            if dict(scope["headers"]).get(b"authorization") != b"Bearer access-new":
                await Response(status_code=401)(scope, receive, send)
                return
        await mcp(scope, receive, send)

    http = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", lifespan="on"))
    thread = Thread(target=http.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not http.started:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        url = f"http://127.0.0.1:{http.servers[0].sockets[0].getsockname()[1]}"
        monkeypatch.setattr(notion, "URL", f"{url}/mcp")

        async def save_expired_login() -> None:
            auth: Any = notion.connect().transport.auth
            storage = auth.token_storage_adapter
            await storage.set_client_info(
                OAuthClientInformationFull(
                    client_id="client-fake",
                    redirect_uris=auth.context.client_metadata.redirect_uris,
                    token_endpoint_auth_method="none",
                    issuer=url,
                )
            )
            expired = OAuthToken(access_token="access-old", refresh_token="refresh-old")
            expired.expires_in = -1
            expired.bound_issuer, expired.bound_client_id = url, "client-fake"
            await storage.set_tokens(expired)
            await storage.set_token_issuer(url)

        asyncio.run(save_expired_login())
        store = notion.NotionRecords()
        with ThreadPoolExecutor(4) as pool:
            calls = [pool.submit(store.find, "Documents", {"Version": 1}) for _ in range(4)]
        errors = [call.exception() for call in calls]
    finally:
        http.should_exit = True
        thread.join(10)
    assert (sent, errors) == (["refresh-old"], [None] * 4)
