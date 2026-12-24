"""Buffer MCP 연결."""

import asyncio
import json
from typing import Any

from fastmcp import Client
from fastmcp.client.auth import BearerAuth

from common.config import require
from common.exceptions import FatalError, ReelforgeError, RetryableError

# 계정 전체 권한의 키를 함께 보내므로 설정으로 바꿀 수 없게 고정한다
URL = "https://mcp.buffer.com/mcp"


def connect() -> Client[Any]:
    return Client(URL, auth=BearerAuth(require("BUFFER_API_KEY")))


async def _read(client: Client[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    if result.is_error:
        raise FatalError(f"Buffer가 {tool} 요청을 거절했습니다. .env의 BUFFER_ 값을 확인하세요.")
    # 첫 칸이 결과이고, 둘째 칸은 남은 호출 한도다
    content: Any = result.content[0] if result.content else None
    try:
        data = json.loads(content.text)
    except (AttributeError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise FatalError(f"Buffer {tool} 응답 형식이 예상과 달라 확인할 수 없습니다.")
    return data


async def check() -> str:
    """채널이 자동 게시할 수 있는 Instagram인지, 게시물을 조회할 수 있는지 본다. 읽기만 한다."""
    channel_id = require("BUFFER_CHANNEL_ID")
    organization_id = require("BUFFER_ORGANIZATION_ID")
    client = connect()
    try:
        async with asyncio.timeout(30), client:
            channel = await _read(client, "get_channel", {"channelId": channel_id})
            posts = await _read(
                client,
                "list_posts",
                {"organizationId": organization_id, "channelIds": [channel_id], "first": 1},
            )
    except ReelforgeError:
        raise
    except Exception as error:
        # 원래 문구에 키가 섞일 수 있어 종류만 남긴다
        raise RetryableError(f"Buffer MCP 호출 실패: {type(error).__name__}") from None
    # 게시물이 없으면 빈 목록이 온다. 목록 자체가 없으면 조회한 것으로 보지 않는다
    if not isinstance(posts.get("edges"), list):
        raise FatalError("Buffer list_posts 응답에 게시물 목록이 없어 확인할 수 없습니다.")
    # 값이 없거나 모르는 값이면 게시할 수 있다고 보지 않는다
    if channel.get("service") != "instagram":
        raise FatalError("BUFFER_CHANNEL_ID가 Instagram 채널이 아닙니다.")
    if channel.get("isDisconnected") is not False or channel.get("isLocked") is not False:
        raise FatalError("Instagram 연결이 정상인지 확인되지 않습니다. Buffer에서 다시 연결하세요.")
    if channel.get("type") != "business":
        raise FatalError("비즈니스 계정으로 확인되지 않아 자동 게시할 수 없습니다.")
    return "business"


def main() -> None:
    try:
        print(f"Buffer 연결 확인: Instagram {asyncio.run(check())} 채널, 게시물 조회 가능")
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
