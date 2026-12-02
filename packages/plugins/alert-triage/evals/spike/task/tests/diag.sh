#!/bin/bash
# What the container holds after a step: credentials, HOME and settings layout, the installed CLIs.
echo "--- diag"
echo "credential-like vars in PID 1 env: $(tr '\0' '\n' < /proc/1/environ | grep -ciE 'api_key|token|secret|password')"
echo "HOME=$HOME  whoami=$(whoami)"
echo "CLAUDE_CONFIG_DIR tree: $(ls /logs/agent/sessions 2>/dev/null | tr '\n' ' ')"
echo "~/.claude: $(ls -A ~/.claude 2>/dev/null | tr '\n' ' ')"
echo "claude cli: $(command -v claude || echo none)  langgraph venv: $(ls /opt/harbor-langgraph-venv/bin/python 2>/dev/null || echo none)"
echo "handoff: $(ls /workspace/handoff 2>/dev/null | tr '\n' ' ')"
for f in /workspace/out/*.who; do [ -e "$f" ] && echo "child env WHO ($(basename $f .who)): $(cat $f)"; done
