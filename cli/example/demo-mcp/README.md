# demo-mcp

A credential/model/MCP smoke task. The task supplies a stdio MCP server with a
`write_csv` tool; the agent must discover and call it to produce the CSV. A
separate verifier checks the CSV and the server's invocation marker. Inspect
the retained agent trajectory as well as the reward when accepting an adapter.

The server uses MCP SDK 1.13.1 (published August 2025). Agent installation and
credentials remain Harbor's responsibility. This is an integration canary, not
a benchmark quality measurement.
