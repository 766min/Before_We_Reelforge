import asyncio
import json
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from adapters import buffer
from common.exceptions import FatalError, RetryableError

CHANNEL = {
    "id": "channel-fake",
    "organizationId": "organization-fake",
    "service": "instagram",
    "type": "business",
    "isDisconnected": False,
    "isLocked": False,
}


@pytest.fixture(autouse=True)
def buffer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUFFER_API_KEY", "key-fake")
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel-fake")
    monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "organization-fake")


EMPTY_POSTS: dict[str, Any] = {"edges": [], "pageInfo": {}}


def _fake_buffer(monkeypatch: pytest.MonkeyPatch, channel: Any, posts: Any = EMPTY_POSTS) -> None:
    """읽기 도구 두 개만 둔다. 확인 코드가 다른 도구를 부르면 실패한다."""
    server = FastMCP("fake-buffer")

    @server.tool()
    def get_channel(channelId: str) -> str:
        if channel is None:
            raise ToolError("key-fake 권한 없음")
        return json.dumps(channel)

    @server.tool()
    def list_posts(organizationId: str, channelIds: list[str], first: int) -> str:
        return json.dumps(posts)

    monkeypatch.setattr(buffer, "connect", lambda: Client(server))


@pytest.mark.parametrize("posts", [{}, {"pageInfo": {}}, {"edges": None}, {"edges": {}}])
def test_missing_post_list_is_not_ready(monkeypatch: pytest.MonkeyPatch, posts: Any) -> None:
    _fake_buffer(monkeypatch, CHANNEL, posts)
    with pytest.raises(FatalError, match="게시물 목록"):
        asyncio.run(buffer.check())


def test_business_channel_without_posts_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_buffer(monkeypatch, CHANNEL)
    assert asyncio.run(buffer.check()) == "business"
    assert buffer.publishing_channel() == "channel-fake"


def test_channel_id_must_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_buffer(monkeypatch, CHANNEL | {"id": "other"})
    with pytest.raises(FatalError, match="BUFFER_CHANNEL_ID"):
        asyncio.run(buffer.checked_channel_id())


@pytest.mark.parametrize("channel_id", ["", " ", "bad channel"])
def test_invalid_channel_id(monkeypatch: pytest.MonkeyPatch, channel_id: str) -> None:
    monkeypatch.setenv("BUFFER_CHANNEL_ID", channel_id)
    with pytest.raises(FatalError, match="BUFFER_CHANNEL_ID"):
        asyncio.run(buffer.checked_channel_id())


@pytest.mark.parametrize(
    "change",
    [
        {"organizationId": "other"},
        {"organizationId": None},
        {"id": None},
        {"service": "threads"},
        {"isDisconnected": True},
        {"isDisconnected": None},
        {"isLocked": True},
        {"isLocked": "false"},
        {"type": "profile"},
        {"type": None},
        {"type": "unknown"},
    ],
)
def test_channel_that_cannot_publish(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    _fake_buffer(monkeypatch, CHANNEL | change)
    with pytest.raises(FatalError):
        asyncio.run(buffer.check())


@pytest.mark.parametrize("field", CHANNEL)
def test_missing_field_is_not_ready(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    _fake_buffer(monkeypatch, {key: value for key, value in CHANNEL.items() if key != field})
    with pytest.raises(FatalError):
        asyncio.run(buffer.check())


def test_unexpected_response_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_buffer(monkeypatch, ["business"])
    with pytest.raises(FatalError, match="형식"):
        asyncio.run(buffer.check())


def test_key_goes_only_to_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUFFER_MCP_URL", "https://example.com/mcp")
    transport: Any = buffer.connect().transport
    assert transport.url == "https://mcp.buffer.com/mcp"


def test_refusal_hides_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_buffer(monkeypatch, None)
    with pytest.raises(FatalError) as caught:
        asyncio.run(buffer.check())
    assert "key-fake" not in str(caught.value)


def test_server_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(buffer, "URL", "http://127.0.0.1:1/mcp")
    with pytest.raises(RetryableError):
        asyncio.run(buffer.check())
