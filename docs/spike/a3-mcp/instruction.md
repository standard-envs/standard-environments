An MCP server named `appmcp` is available to you over stdio (it is launched as
`python3 /opt/mcp/server.py` inside this container).

1. Call its `record_order` tool three times with the items `widget`, `gadget`, and `doohickey`.
2. Then use your normal shell tools to read `/app/mcp_state.txt` and write its line count to `/app/count.txt`.
