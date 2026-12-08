"""The official github-mcp-server over stdio, limited to a fixed list of tools."""

import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastmcp.client.transports import StdioTransport
from langchain.mcp import MCPAdapter
from langchain_core.tools import BaseTool

# The App has no issues permission, so the issue tools would always answer 403.
READ_TOOLS = (
    "get_commit",
    "get_file_contents",
    "get_global_security_advisory",
    "get_repository_tree",
    "list_commits",
    "list_global_security_advisories",
    "list_pull_requests",
    "list_repository_security_advisories",
    "pull_request_read",
    "search_code",
    "search_pull_requests",
)


def github_server(
    *,
    token: str,
    host: str | None = None,
    tools: Sequence[str] = READ_TOOLS,
    command: str = "github-mcp-server",
) -> StdioTransport:
    """Describe the server: `tools` is everything it exposes, and `host` replaces github.com."""
    env = {"GITHUB_PERSONAL_ACCESS_TOKEN": token, "GITHUB_TOOLS": ",".join(tools)}
    if host is not None:
        env["GITHUB_HOST"] = host
    # The stdio client passes a child only a short safe list, and the eval's world CA is set here.
    if ca_bundle := os.environ.get("SSL_CERT_FILE"):
        env["SSL_CERT_FILE"] = ca_bundle
    return StdioTransport(command=command, args=["stdio"], env=env)


@asynccontextmanager
async def github_tools(server: StdioTransport) -> AsyncIterator[list[BaseTool]]:
    """Run the server for the block and yield its tools, which are async-only."""
    async with MCPAdapter(server) as adapter:
        yield await adapter.list_tools()
