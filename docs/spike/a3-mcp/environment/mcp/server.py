"""In-container MCP server over stdio.

Runs INSIDE the agent container, so anything it writes lands on the same
filesystem the agent's own bash/file tools operate on.
"""

from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("appmcp")

STATE = Path("/app/mcp_state.txt")


@mcp.tool()
def record_order(item: str) -> str:
    """Append an order to the shared app state file and return a confirmation."""
    with STATE.open("a") as f:
        f.write(item + "\n")
    return f"recorded:{item}"


@mcp.tool()
def whoami() -> str:
    """Return the PID/namespace evidence proving this runs in the agent container."""
    import os
    import socket

    return f"host={socket.gethostname()} pid={os.getpid()} cwd={os.getcwd()}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
