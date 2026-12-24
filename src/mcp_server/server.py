"""MCP 서버 (Streamable HTTP). 인증이 없으니 밖으로 포트를 열지 않는다."""

from fastmcp import FastMCP

from common.config import optional, positive_int
from common.logger import setup_logging
from mcp_server.tools import register_all_tools

mcp = FastMCP("reelforge")
register_all_tools(mcp)


def main() -> None:
    setup_logging()
    mcp.run(
        transport="streamable-http",
        host=optional("MCP_HOST", "127.0.0.1"),
        port=positive_int("MCP_PORT", 8000),
        show_banner=False,
    )


if __name__ == "__main__":
    main()
