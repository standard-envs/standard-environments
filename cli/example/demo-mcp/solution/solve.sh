#!/bin/bash
set -euo pipefail
/opt/mcp/bin/python - <<'PY'
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    server = StdioServerParameters(command='/opt/mcp/bin/python', args=['/opt/task-tools/server.py'])
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool('write_csv', {
                'filename': 'summary.csv',
                'rows': [['Region', 'Revenue'], ['North', '1200.50'], ['South', '980.00'], ['East', '1500.00']],
            })
            if result.is_error:
                raise RuntimeError(result)

asyncio.run(main())
PY
