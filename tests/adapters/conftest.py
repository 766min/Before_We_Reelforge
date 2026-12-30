"""adapters 테스트에 적용하는 설정."""

import pytest


@pytest.fixture(autouse=True)
def _no_real_mcp_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """.env에 적힌 MCP 주소로 가지 않게 한다. MCP_SERVER_URL보다 먼저 쓰여 테스트 서버를 가린다."""
    monkeypatch.delenv("NOTION_LOCAL_MCP_URL", raising=False)
