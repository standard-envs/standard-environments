#!/bin/bash
# Acts as a stdio MCP client, exactly as a compatible agent CLI would:
# spawns `python3 /opt/mcp/server.py` as a subprocess in THIS container.
set -euo pipefail

python3 - <<'PY'
import asyncio

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    params = StdioServerParameters(command="python3", args=["/opt/mcp/server.py"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("tools:", [t.name for t in tools.tools])

            who = await session.call_tool("whoami", {})
            print("whoami:", who.content[0].text)

            for item in ("widget", "gadget", "doohickey"):
                res = await session.call_tool("record_order", {"item": item})
                print("called record_order:", res.content[0].text)


asyncio.run(main())
PY

# The agent's OWN shell tools now see what the MCP server wrote — same filesystem.
echo "agent shell sees:"
cat /app/mcp_state.txt
wc -l < /app/mcp_state.txt | tr -d ' ' > /app/count.txt
echo "count.txt=$(cat /app/count.txt)"
