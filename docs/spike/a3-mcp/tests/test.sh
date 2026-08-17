#!/bin/bash
set -uo pipefail
mkdir -p /logs/verifier

reward=1
fail() { echo "FAIL: $1"; reward=0; }

echo "--- mcp_state.txt ---"
cat /app/mcp_state.txt 2>/dev/null || echo "(missing)"
echo "--- count.txt ---"
cat /app/count.txt 2>/dev/null || echo "(missing)"
echo "---"

[ -f /app/mcp_state.txt ] || fail "MCP server never wrote /app/mcp_state.txt"
[ -f /app/count.txt ] || fail "agent shell never wrote /app/count.txt"

for item in widget gadget doohickey; do
  grep -qx "$item" /app/mcp_state.txt 2>/dev/null || fail "missing item $item"
done

[ "$(cat /app/count.txt 2>/dev/null)" = "3" ] || fail "count.txt != 3"

echo "$reward" > /logs/verifier/reward.txt
echo "REWARD=$reward"
