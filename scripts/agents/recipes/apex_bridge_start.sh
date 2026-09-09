#!/bin/sh
# Harbor healthcheck; the task environment owns the proxy and its subprocesses.
set -eu
/usr/local/bin/apex-stage
if ! test -f /tmp/ge-apex-bridge.pid || ! kill -0 "$(cat /tmp/ge-apex-bridge.pid)" 2>/dev/null; then
  /opt/ge-agents/archipelago/source/agents/.venv/bin/python /usr/local/lib/ge-apex-bridge.py >/logs/agent/apex-bridge.log 2>&1 &
  echo "$!" >/tmp/ge-apex-bridge.pid
fi
curl -s --max-time 3 -o /dev/null http://127.0.0.1:8010/mcp
