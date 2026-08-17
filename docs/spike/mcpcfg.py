import json
import logging

from harbor.agents.installed.claude_code import ClaudeCode
from harbor.agents.installed.codex import Codex
from harbor.models.task.config import MCPServerConfig

servers = [
    MCPServerConfig(
        name="appmcp", transport="stdio", command="python3", args=["/opt/mcp/server.py"]
    ),
    MCPServerConfig(
        name="httpmcp", transport="streamable-http", url="http://localhost:8000/mcp"
    ),
    MCPServerConfig(name="ssemcp", transport="sse", url="http://localhost:8001/sse"),
]

cc = object.__new__(ClaudeCode)
cc.mcp_servers = servers
print("=== claude-code registration command ===")
print(cc._build_register_mcp_servers_command())

cx = object.__new__(Codex)
cx.mcp_servers = servers
cx.logger = logging.getLogger("x")
cfg = {}
# find the method that injects mcp servers
import inspect

for name, m in inspect.getmembers(Codex, inspect.isfunction):
    src = inspect.getsource(m)
    if "mcp_servers = config.setdefault" in src:
        print("=== codex method:", name, "===")
        out = m(cx, dict(cfg)) if len(inspect.signature(m).parameters) == 2 else None
        print(json.dumps(out, indent=2))
