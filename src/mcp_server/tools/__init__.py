from fastmcp import FastMCP

from mcp_server.tools.notion import register_notion_tools
from mcp_server.tools.slack import register_slack_tools


def register_all_tools(mcp: FastMCP) -> None:
    register_notion_tools(mcp)
    register_slack_tools(mcp)
