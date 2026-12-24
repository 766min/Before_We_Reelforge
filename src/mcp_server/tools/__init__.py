from fastmcp import FastMCP

from mcp_server.tools.slack import register_slack_tools


def register_all_tools(mcp: FastMCP) -> None:
    register_slack_tools(mcp)
