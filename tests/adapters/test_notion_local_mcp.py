import asyncio
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from threading import Thread
from typing import Any

import httpx
import pytest
import uvicorn
from fastmcp import Client

from adapters import notion
from adapters.slack import SlackNotifier
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from mcp_server.server import build_http_app, mcp

Reply = Callable[[httpx.Request], httpx.Response]

_DS_IDS = {
    "NOTION_DOCUMENTS_DATA_SOURCE_ID": "11111111-1111-1111-1111-111111111111",
    "NOTION_PERSONAS_DATA_SOURCE_ID": "22222222-2222-2222-2222-222222222222",
    "NOTION_STORYBOARDS_DATA_SOURCE_ID": "33333333-3333-3333-3333-333333333333",
    "NOTION_PUBLICATIONS_DATA_SOURCE_ID": "44444444-4444-4444-4444-444444444444",
}


def _api_schema(env_name: str) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for column, spec in notion.COLUMNS[env_name].items():
        kind, *rest = spec.split()
        if kind == "text":
            properties[column] = {"type": "rich_text", "rich_text": {}}
        elif kind == "person":
            properties[column] = {"type": "people", "people": {}}
        elif kind == "relation":
            target_id = _DS_IDS[rest[0]]
            properties[column] = {
                "type": "relation",
                "relation": {"data_source_id": target_id, "database_id": target_id},
            }
        elif kind in ("select", "multi_select", "status"):
            properties[column] = {
                "type": kind,
                kind: {"options": [{"name": opt} for opt in rest]},
            }
        else:
            properties[column] = {"type": kind, kind: {}}
    return {"object": "data_source", "id": _DS_IDS[env_name], "properties": properties}


def _mock_local_notion(monkeypatch: pytest.MonkeyPatch, reply: Reply) -> None:
    monkeypatch.setenv("NOTION_MCP_TOKEN", "ntn_secret_fake_token_12345")
    for name, ds_id in _DS_IDS.items():
        monkeypatch.setenv(name, ds_id)
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(reply))
    monkeypatch.setattr("mcp_server.tools.notion.httpx.AsyncClient", client)
    monkeypatch.setattr(notion, "connect", lambda login=False: Client(mcp))


def test_local_mode_connects_without_oauth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("NOTION_MCP_MODE", "local")
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:8000/mcp")
    transport: Any = notion.connect().transport
    assert transport.url == "http://127.0.0.1:8000/mcp"
    assert transport.auth is None


def test_local_mode_prefers_notion_local_mcp_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("NOTION_MCP_MODE", "local")
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setenv("NOTION_LOCAL_MCP_URL", "http://127.0.0.1:9000/mcp")
    transport: Any = notion.connect().transport
    assert transport.url == "http://127.0.0.1:9000/mcp"
    assert transport.auth is None


def test_invalid_notion_mcp_mode_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTION_MCP_MODE", "unknown")
    with pytest.raises(FatalError, match="NOTION_MCP_MODE"):
        notion.connect()


def test_local_mcp_check_all_four_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    by_id = {ds_id: env_name for env_name, ds_id in _DS_IDS.items()}

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer ntn_secret_fake_token_12345"
        assert request.headers["notion-version"] == "2025-09-03"
        ds_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=_api_schema(by_id[ds_id]))

    _mock_local_notion(monkeypatch, reply)
    asyncio.run(notion.check())


def test_local_mcp_create_find_set_status_and_publish_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pub_ds = _DS_IDS["NOTION_PUBLICATIONS_DATA_SOURCE_ID"]
    sb_page_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    page_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    page_url = f"https://app.notion.com/p/pub-1-{page_id.replace('-', '')}"
    stored: dict[str, Any] = {}

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/v1/data_sources/{pub_ds}":
            return httpx.Response(200, json=_api_schema("NOTION_PUBLICATIONS_DATA_SOURCE_ID"))
        if request.method == "POST" and path == f"/v1/data_sources/{pub_ds}/query":
            if not stored:
                return httpx.Response(200, json={"results": [], "has_more": False})
            return httpx.Response(200, json={"results": [stored], "has_more": False})
        if request.method == "POST" and path == "/v1/pages":
            body = json.loads(request.content)
            title = body["properties"]["Title"]["title"][0]["text"]["content"]
            vid = body["properties"]["Video ID"]["rich_text"][0]["text"]["content"]
            ver = body["properties"]["Video Version"]["number"]
            drive_id = body["properties"]["Drive File ID"]["rich_text"][0]["text"]["content"]
            vhash = body["properties"]["Video Hash"]["rich_text"][0]["text"]["content"]
            stored.clear()
            stored.update(
                {
                    "object": "page",
                    "id": page_id,
                    "url": page_url,
                    "parent": {"type": "data_source_id", "data_source_id": pub_ds},
                    "in_trash": False,
                    "archived": False,
                    "properties": {
                        "Title": {"type": "title", "title": [{"plain_text": title}]},
                        "Video ID": {"type": "rich_text", "rich_text": [{"plain_text": vid}]},
                        "Video Version": {"type": "number", "number": ver},
                        "Drive File ID": {
                            "type": "rich_text",
                            "rich_text": [{"plain_text": drive_id}],
                        },
                        "Video Hash": {"type": "rich_text", "rich_text": [{"plain_text": vhash}]},
                        "Storyboard": {"type": "relation", "relation": [{"id": sb_page_id}]},
                        "Review Decision": {"type": "select", "select": None},
                        "Publish Status": {"type": "status", "status": {"name": "NOT_STARTED"}},
                        "Scheduled At": {"type": "date", "date": None},
                        "Buffer Post ID": {"type": "rich_text", "rich_text": []},
                        "Instagram URL": {"type": "url", "url": None},
                    },
                }
            )
            return httpx.Response(200, json=stored)
        if request.method == "GET" and path == f"/v1/pages/{page_id}":
            return httpx.Response(200, json=stored)
        if request.method == "PATCH" and path == f"/v1/pages/{page_id}":
            patch_props = json.loads(request.content)["properties"]
            for col, val in patch_props.items():
                if "select" in val:
                    stored["properties"][col] = {"type": "select", "select": val["select"]}
                elif "status" in val:
                    stored["properties"][col] = {"type": "status", "status": val["status"]}
                elif "date" in val:
                    stored["properties"][col] = {"type": "date", "date": val["date"]}
                elif "rich_text" in val:
                    text = val["rich_text"][0]["text"]["content"]
                    stored["properties"][col] = {
                        "type": "rich_text",
                        "rich_text": [{"plain_text": text}],
                    }
                elif "url" in val:
                    stored["properties"][col] = {"type": "url", "url": val["url"]}
            return httpx.Response(200, json=stored)
        return httpx.Response(404, json={"code": "object_not_found"})

    _mock_local_notion(monkeypatch, reply)
    store = notion.NotionRecords()
    key: dict[str, str | int] = {"Video ID": "video-1", "Video Version": 1}
    assert store.find("Publications", key) is None

    created = store.create(
        "Publications",
        {
            "Title": "게시 1",
            "Video ID": "video-1",
            "Video Version": 1,
            "Drive File ID": "drive-file-1",
            "Video Hash": "a" * 64,
            "Storyboard": [sb_page_id],
        },
    )
    assert created["url"] == page_url

    store.set_status("Publications", key, "Review Decision", "APPROVED", page_id=page_id)
    scheduled = datetime(2026, 12, 30, 9, 30, tzinfo=UTC)
    store.set_publish_info(
        key,
        {"Scheduled At": scheduled, "Buffer Post ID": "post-1"},
        page_id=page_id,
        expected_scheduled_at="empty",
    )
    read_row = store.read("Publications", key, page_id)
    assert read_row["Review Decision"] == "APPROVED"
    assert read_row["Buffer Post ID"] == "post-1"
    assert read_row["date:Scheduled At:start"] == "2026-12-30T09:30:00+00:00"


def test_local_mcp_preserves_backslashes_and_special_characters_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_ds = _DS_IDS["NOTION_DOCUMENTS_DATA_SOURCE_ID"]
    page_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    page_url = f"https://app.notion.com/p/doc-1-{page_id.replace('-', '')}"
    special_title = r"C:\til\[시험]_*~`$<> {}|^\\"
    special_drive_id = r"drive_file\id_[v1]"
    special_doc_id = r"SRC::git\repo::doc_1"
    stored: dict[str, Any] = {}

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/v1/data_sources/{doc_ds}":
            return httpx.Response(200, json=_api_schema("NOTION_DOCUMENTS_DATA_SOURCE_ID"))
        if request.method == "POST" and path == f"/v1/data_sources/{doc_ds}/query":
            return httpx.Response(
                200, json={"results": [stored] if stored else [], "has_more": False}
            )
        if request.method == "POST" and path == "/v1/pages":
            props = json.loads(request.content)["properties"]
            stored.clear()
            stored.update(
                {
                    "object": "page",
                    "id": page_id,
                    "url": page_url,
                    "parent": {"type": "data_source_id", "data_source_id": doc_ds},
                    "in_trash": False,
                    "archived": False,
                    "properties": {
                        "Title": {
                            "type": "title",
                            "title": [
                                {"plain_text": props["Title"]["title"][0]["text"]["content"]}
                            ],
                        },
                        "Document ID": {
                            "type": "rich_text",
                            "rich_text": [
                                {
                                    "plain_text": props["Document ID"]["rich_text"][0]["text"][
                                        "content"
                                    ]
                                }
                            ],
                        },
                        "Version": {"type": "number", "number": props["Version"]["number"]},
                        "Type": {"type": "select", "select": props["Type"]["select"]},
                        "Drive File ID": {
                            "type": "rich_text",
                            "rich_text": [
                                {
                                    "plain_text": props["Drive File ID"]["rich_text"][0]["text"][
                                        "content"
                                    ]
                                }
                            ],
                        },
                        "Content Hash": {
                            "type": "rich_text",
                            "rich_text": [
                                {
                                    "plain_text": props["Content Hash"]["rich_text"][0]["text"][
                                        "content"
                                    ]
                                }
                            ],
                        },
                    },
                }
            )
            return httpx.Response(200, json=stored)
        if request.method == "GET" and path == f"/v1/pages/{page_id}":
            return httpx.Response(200, json=stored)
        return httpx.Response(404, json={"code": "object_not_found"})

    _mock_local_notion(monkeypatch, reply)
    store = notion.NotionRecords()
    key: dict[str, str | int] = {"Document ID": special_doc_id, "Version": 1}
    values: dict[str, str | int | float | list[str]] = {
        "Title": special_title,
        "Document ID": special_doc_id,
        "Version": 1,
        "Type": "RAW",
        "Drive File ID": special_drive_id,
        "Content Hash": "b" * 64,
    }
    created = store.create("Documents", values)
    found = store.find("Documents", key)
    read_row = store.read("Documents", key, page_id)
    for row in (created, found, read_row):
        assert row is not None
        assert row["Title"] == special_title
        assert row["Document ID"] == special_doc_id
        assert row["Drive File ID"] == special_drive_id


def test_local_mcp_rejects_missing_data_source_config(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        return httpx.Response(200, json={})

    _mock_local_notion(monkeypatch, reply)
    monkeypatch.delenv("NOTION_PERSONAS_DATA_SOURCE_ID")
    with pytest.raises(FatalError):
        notion.NotionRecords().find("Publications", {"Video ID": "video-1", "Video Version": 1})
    assert not called


def test_local_mcp_rejects_out_of_scope_data_source_and_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_ds = "99999999-9999-9999-9999-999999999999"
    outside_page = "88888888-8888-8888-8888-888888888888"
    called: list[tuple[str, str]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        called.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == f"/v1/pages/{outside_page}":
            return httpx.Response(
                200,
                json={
                    "object": "page",
                    "id": outside_page,
                    "url": f"https://app.notion.com/p/secret-{outside_page.replace('-', '')}",
                    "parent": {"type": "data_source_id", "data_source_id": outside_ds},
                    "in_trash": False,
                    "archived": False,
                    "properties": {},
                },
            )
        return httpx.Response(200, json={})

    _mock_local_notion(monkeypatch, reply)

    async def call_tools() -> None:
        async with Client(mcp) as client:
            for tool, args in (
                ("notion-fetch", {"id": f"collection://{outside_ds}"}),
                (
                    "notion-query-data-sources",
                    {"data": {"data_source_url": f"collection://{outside_ds}", "limit": 1}},
                ),
                (
                    "notion-create-pages",
                    {
                        "parent": {"data_source_id": outside_ds},
                        "pages": [{"properties": {"Title": "외부"}}],
                    },
                ),
            ):
                res = await client.call_tool(tool, args, raise_on_error=False)
                assert res.is_error
                assert "restricted_resource" in str(res.content)
            assert not called

            fetch_out = await client.call_tool(
                "notion-fetch", {"id": outside_page}, raise_on_error=False
            )
            assert fetch_out.is_error
            assert "restricted_resource" in str(fetch_out.content)

            update_out = await client.call_tool(
                "notion-update-page",
                {
                    "page_id": outside_page,
                    "command": "update_properties",
                    "properties": {"Title": "변조"},
                },
                raise_on_error=False,
            )
            assert update_out.is_error
            assert "restricted_resource" in str(update_out.content)

    asyncio.run(call_tools())
    assert all(method != "PATCH" for method, _ in called)


def test_local_mcp_trashed_page_raises_manual_required(monkeypatch: pytest.MonkeyPatch) -> None:
    pub_ds = _DS_IDS["NOTION_PUBLICATIONS_DATA_SOURCE_ID"]
    page_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    page_url = f"https://app.notion.com/p/pub-1-{page_id.replace('-', '')}"
    trashed = {
        "object": "page",
        "id": page_id,
        "url": page_url,
        "parent": {"type": "data_source_id", "data_source_id": pub_ds},
        "in_trash": True,
        "archived": False,
        "properties": {
            "Video ID": {"type": "rich_text", "rich_text": [{"plain_text": "video-1"}]},
            "Video Version": {"type": "number", "number": 1},
        },
    }
    _mock_local_notion(monkeypatch, lambda request: httpx.Response(200, json=trashed))
    with pytest.raises(ManualRequiredError, match="휴지통"):
        notion.NotionRecords().read(
            "Publications", {"Video ID": "video-1", "Video Version": 1}, page_id
        )


def test_local_mcp_rate_limit_preserves_retry_after_without_leaking_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "12"},
            json={"code": "rate_limited", "message": "ntn_secret_fake_token_12345"},
        )

    _mock_local_notion(monkeypatch, reply)
    with pytest.raises(RetryableError) as caught:
        notion.NotionRecords().find("Publications", {"Video ID": "video-1", "Video Version": 1})
    assert caught.value.retry_after == 12
    assert "ntn_secret_fake_token_12345" not in str(caught.value)


def test_non_loopback_mcp_server_requires_auth_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_HOST", "0.0.0.0")
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    with pytest.raises(FatalError, match="MCP_AUTH_TOKEN"):
        build_http_app()


def test_http_mcp_server_enforces_bearer_token_for_notion_and_slack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "mcp-shared-secret")
    monkeypatch.setenv("NOTION_MCP_MODE", "local")
    monkeypatch.setenv("NOTION_MCP_TOKEN", "ntn_secret_fake_token_12345")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/fake")
    for name, ds_id in _DS_IDS.items():
        monkeypatch.setenv(name, ds_id)

    by_id = {ds_id: env_name for env_name, ds_id in _DS_IDS.items()}
    slack_sent: list[str] = []

    def external_reply(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.notion.com":
            return httpx.Response(200, json=_api_schema(by_id[req.url.path.rsplit("/", 1)[-1]]))
        slack_sent.append(req.content.decode("utf-8"))
        return httpx.Response(200)

    monkeypatch.setattr(
        "mcp_server.tools.notion.httpx.AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(external_reply)),
    )

    http = uvicorn.Server(
        uvicorn.Config(build_http_app(), host="127.0.0.1", port=0, log_level="error", lifespan="on")
    )
    thread = Thread(target=http.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not http.started:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        port = http.servers[0].sockets[0].getsockname()[1]
        mcp_url = f"http://127.0.0.1:{port}/mcp"
        monkeypatch.setenv("MCP_SERVER_URL", mcp_url)

        # 인증 없는 요청과 잘못된 토큰 요청은 HTTP 401로 거절된다
        unauth = httpx.post(mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert unauth.status_code == 401
        wrong = httpx.post(
            mcp_url,
            headers={"Authorization": "Bearer wrong-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert wrong.status_code == 401

        # 올바른 MCP_AUTH_TOKEN을 가진 Notion·Slack 클라이언트는 정상 동작한다
        asyncio.run(notion.check())
        SlackNotifier().send("인증 테스트")
        assert [json.loads(item) for item in slack_sent] == [{"text": "인증 테스트"}]
    finally:
        http.should_exit = True
        thread.join(10)
