"""Slack 도구."""

import html

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from common.config import require
from common.logger import mask


def register_slack_tools(mcp: FastMCP) -> None:
    @mcp.tool()
    async def send_slack_message(text: str) -> str:
        """Slack Incoming Webhook으로 메시지 한 건을 보낸다."""
        url = require("SLACK_WEBHOOK_URL")
        # AI가 쓴 글에 <!channel>이 섞여도 전체 호출이 되지 않게 한다
        body = {"text": html.escape(mask(text), quote=False)}
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(url, json=body)
        except httpx.HTTPError as error:
            # 연결도 못 했으면 안 간 것이고, 그 뒤에 끊기면 갔는지 알 수 없다
            unsent = isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)
            kind = "RetryableError" if unsent else "ManualRequiredError"
            # 예외 문구에 Webhook URL이 섞일 수 있어 종류만 남긴다
            raise ToolError(f"{kind}: {type(error).__name__}") from None
        if response.status_code != 200:
            if response.status_code == 429:
                wait = response.headers.get("Retry-After", "")
                # 헤더 원문은 오류에 넣지 않는다. 앞의 0을 떼면 네 자리로 너무 긴지 알 수 있다
                digits = wait.lstrip("0")[:4] if wait.isascii() and wait.isdigit() else ""
                seconds = int(digits or 0)
                raise ToolError(f"RetryableError: HTTP 429, Retry-After={seconds}")
            kind = "ManualRequiredError" if response.status_code >= 500 else "FatalError"
            raise ToolError(f"{kind}: HTTP {response.status_code}")
        return "sent"
