"""MCP 서버 (Streamable HTTP). 운영·컨테이너에서는 Bearer 토큰으로 호출을 제한한다."""

import hmac

import uvicorn
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from starlette.applications import Starlette

from common.config import optional, positive_int
from common.exceptions import FatalError
from common.logger import setup_logging
from mcp_server.tools import register_all_tools

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _BearerTokenVerifier(TokenVerifier):
    """환경변수의 서비스 공유 토큰과 일치하는 Bearer 요청만 허용한다."""

    def __init__(self, expected: str) -> None:
        super().__init__()
        self._expected = expected

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token, self._expected):
            return AccessToken(token=token, client_id="reelforge-app", scopes=[])
        return None


mcp = FastMCP("reelforge")
register_all_tools(mcp)


def build_http_app() -> Starlette:
    """MCP HTTP 앱을 만든다. 비로컬 주소로 열 때는 MCP_AUTH_TOKEN이 필수다."""
    host = optional("MCP_HOST", "127.0.0.1")
    token = optional("MCP_AUTH_TOKEN", "")
    if host not in _LOOPBACK_HOSTS and not token:
        raise FatalError(
            "외부 또는 컨테이너 주소로 MCP 서버를 열 때는 MCP_AUTH_TOKEN이 필요합니다."
        )
    verifier = _BearerTokenVerifier(token) if token else None
    return mcp.http_app(transport="streamable-http", auth=verifier)


def main() -> None:
    setup_logging()
    host = optional("MCP_HOST", "127.0.0.1")
    port = positive_int("MCP_PORT", 8000)
    app = build_http_app()
    uvicorn.run(app, host=host, port=port, log_config=None)


if __name__ == "__main__":
    main()
