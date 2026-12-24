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
            # 예외 문구에 Webhook URL이 섞일 수 있어 종류만 남긴다
            raise ToolError(f"RetryableError: {type(error).__name__}") from None
        if response.status_code != 200:
            retry = response.status_code == 429 or response.status_code >= 500
            kind = "RetryableError" if retry else "FatalError"
            raise ToolError(f"{kind}: HTTP {response.status_code}")
        return "sent"
