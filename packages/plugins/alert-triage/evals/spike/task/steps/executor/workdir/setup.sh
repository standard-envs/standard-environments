#!/bin/bash
# Name this step for the router, then skip the agent (exit 78) when triage left no prompt.
echo executor > /workspace/.ge-step
[ -s /workspace/handoff/executor-prompt.md ] || exit 78
