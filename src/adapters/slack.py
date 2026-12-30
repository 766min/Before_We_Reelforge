"""MCP 서버의 Slack 도구로 알림을 보낸다."""

import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor

from fastmcp import Client

from common.config import optional
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.logger import mask

from .mcp_log import carried, failed


class SlackNotifier:
    """ports.notifier.Notifier를 Slack MCP로 채운다."""

    def send(self, text: str) -> None:
        text = mask(text)  # MCP 서버는 우리 키를 몰라서 넘기기 전에 가린다
        # asyncio.run은 비동기 코드 안에서 못 불러서 다른 스레드에서 돌린다
        with ThreadPoolExecutor(1) as pool:
            pool.submit(carried(asyncio.run), self._send(text)).result()

    async def _send(self, text: str) -> None:
        url = optional("MCP_SERVER_URL", "http://127.0.0.1:8000/mcp")
        token = optional("MCP_AUTH_TOKEN", "")
        kind: type[ReelforgeError] = RetryableError
        started = time.monotonic()
        try:
            client = Client(url, auth=token) if token else Client(url)
            async with asyncio.timeout(15), client:
                kind = ManualRequiredError  # 여기부터 끊기면 Slack에 갔는지 알 수 없다
                result = await client.call_tool(
                    "send_slack_message", {"text": text}, raise_on_error=False
                )
        except Exception as error:
            lost = kind(f"MCP 서버 호출 실패: {type(error).__name__}")
            tool = "connect" if kind is RetryableError else "send_slack_message"
            failed(tool, lost, started, service="slack", error=type(error).__name__)
            raise lost from None
        if result.is_error:
            # MCP를 건너면 예외 종류가 사라져서, 서버가 문구에 적은 이름으로 되살린다
            content = str(result.content)
            kinds = (RetryableError, ManualRequiredError)
            kind = next((k for k in kinds if k.__name__ in content), FatalError)
            failure = kind("Slack 알림 전송 실패")
            wait = re.search(r"Retry-After=(\d+)", content)
            if wait and isinstance(failure, RetryableError):
                failure.retry_after = int(wait[1])
            failed("send_slack_message", failure, started, error="ToolError")
            raise failure
