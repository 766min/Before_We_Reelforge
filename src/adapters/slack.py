"""MCP 서버의 Slack 도구로 알림을 보낸다."""

import asyncio

from fastmcp import Client

from common.config import optional
from common.exceptions import FatalError, RetryableError


class SlackNotifier:
    """ports.notifier.Notifier를 Slack MCP로 채운다."""

    def send(self, text: str) -> None:
        asyncio.run(self._send(text))

    async def _send(self, text: str) -> None:
        url = optional("MCP_SERVER_URL", "http://127.0.0.1:8000/mcp")
        try:
            async with asyncio.timeout(15), Client(url) as client:
                result = await client.call_tool(
                    "send_slack_message", {"text": text}, raise_on_error=False
                )
        except Exception as error:
            raise RetryableError(f"MCP 서버 호출 실패: {type(error).__name__}") from None
        if result.is_error:
            # MCP를 건너면 예외 종류가 사라져서, 서버가 문구에 적은 이름으로 되살린다
            kind = RetryableError if "RetryableError" in str(result.content) else FatalError
            raise kind("Slack 알림 전송 실패")
