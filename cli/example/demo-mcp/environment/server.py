"""Task-owned CSV tools, exposed over standard MCP stdio."""

import csv
from pathlib import Path

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("task-files")


@mcp.tool()
def write_csv(filename: str, rows: list[list[str]]) -> str:
    """Write CSV rows to a filename under /app. Include the header as the first row."""
    if Path(filename).name != filename:
        raise ValueError("Use a filename without directories")
    path = Path("/app") / filename
    with path.open("w", newline="") as stream:
        csv.writer(stream).writerows(rows)
    Path("/app/mcp-tool-used.txt").write_text("write_csv")
    return f"Wrote {len(rows)} rows to {path}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
