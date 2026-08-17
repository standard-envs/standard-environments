import json
import logging

from harbor.agents.installed.codex import Codex
from harbor.models.task.config import MCPServerConfig

servers = [
    MCPServerConfig(
        name="appmcp", transport="stdio", command="python3", args=["/opt/mcp/server.py"]
    ),
    MCPServerConfig(
        name="httpmcp", transport="streamable-http", url="http://localhost:8000/mcp"
    ),
]
cx = object.__new__(Codex)
cx.mcp_servers = servers
cx.logger = logging.getLogger("x")
cx._base_config = {}
cx._model = None
out = cx._build_effective_config({})
print("=== codex effective config (TOML table) ===")
print(json.dumps(out, indent=2))
