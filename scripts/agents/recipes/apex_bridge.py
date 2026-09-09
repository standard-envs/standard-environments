"""Expose the sampled task's MCP configuration over loopback HTTP."""

import json
from pathlib import Path

from fastmcp.server import create_proxy

if __name__ == "__main__":
    proxy = create_proxy(
        json.loads(Path(__file__).with_name("apex-mcp.json").read_text())
    )
    proxy.run(transport="http", host="127.0.0.1", port=8010, show_banner=False)
