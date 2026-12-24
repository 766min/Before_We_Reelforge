"""Buffer MCP 연결."""

import asyncio
import json
from typing import Any

from fastmcp import Client
from fastmcp.client.auth import BearerAuth

from common.config import optional, require
from common.exceptions import FatalError, ReelforgeError, RetryableError


def connect() -> Client[Any]:
    url = optional("BUFFER_MCP_URL", "https://mcp.buffer.com/mcp")
    return Client(url, auth=BearerAuth(require("BUFFER_API_KEY")))


async def _read(client: Client[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    if result.is_error:
        raise FatalError(f"Buffer가 {tool} 요청을 거절했습니다. .env의 BUFFER_ 값을 확인하세요.")
    # 첫 칸이 결과이고, 둘째 칸은 남은 호출 한도다
    content: Any = result.content[0]
    data: dict[str, Any] = json.loads(content.text)
    return data


async def check() -> str:
    """채널이 자동 게시할 수 있는 Instagram인지, 게시물을 조회할 수 있는지 본다. 읽기만 한다."""
    channel_id = require("BUFFER_CHANNEL_ID")
    organization_id = require("BUFFER_ORGANIZATION_ID")
    client = connect()
    try:
        async with asyncio.timeout(30), client:
            channel = await _read(client, "get_channel", {"channelId": channel_id})
            await _read(
                client,
                "list_posts",
                {"organizationId": organization_id, "channelIds": [channel_id], "first": 1},
            )
    except ReelforgeError:
        raise
    except Exception as error:
        # 원래 문구에 키가 섞일 수 있어 종류만 남긴다
        raise RetryableError(f"Buffer MCP 호출 실패: {type(error).__name__}") from None
    if channel["service"] != "instagram":
        raise FatalError("BUFFER_CHANNEL_ID가 Instagram 채널이 아닙니다.")
    if channel["isDisconnected"] or channel["isLocked"]:
        raise FatalError("Instagram 연결이 끊겼거나 잠겼습니다. Buffer에서 다시 연결하세요.")
    if channel["type"] == "profile":
        raise FatalError("개인 계정은 자동 게시할 수 없습니다. 프로페셔널 계정으로 바꾸세요.")
    return str(channel["type"])


def main() -> None:
    try:
        print(f"Buffer 연결 확인: Instagram {asyncio.run(check())} 채널, 게시물 조회 가능")
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
