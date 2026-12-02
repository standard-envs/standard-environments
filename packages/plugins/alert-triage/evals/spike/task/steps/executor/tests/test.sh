#!/bin/bash
# With a prompt, reward 1 when the router ran the executor child; without one, when it skipped the step.
# A stub child also leaves the instruction it got, and that must be the prompt file's bytes.
mkdir -p /logs/verifier
bash /tests/diag.sh 2>&1 || true
if [ -s /workspace/handoff/executor-prompt.md ]; then want='"step": "executor"'; ran=1; else want='"event": "skipped"'; ran=0; fi
if grep -q "$want" /logs/agent/router.jsonl 2>/dev/null; then r=1.0; else r=0.0; fi
if [ -e /workspace/out/executor.instruction ] && ! cmp -s /workspace/handoff/executor-prompt.md /workspace/out/executor.instruction; then r=0.0; fi
printf '{"reward": %s, "ran": %s}\n' "$r" "$ran" > /logs/verifier/reward.json
