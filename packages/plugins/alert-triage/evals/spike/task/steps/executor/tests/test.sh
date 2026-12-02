#!/bin/bash
# With a prompt, reward 1 when the executor child got exactly its bytes; without one, when no executor child ran.
mkdir -p /logs/verifier
bash /tests/diag.sh 2>&1 || true
if [ -s /workspace/handoff/executor-prompt.md ]; then
  if cmp -s /workspace/handoff/executor-prompt.md /workspace/out/executor.instruction; then r=1.0; else r=0.0; fi
  ran=1
else
  if [ ! -e /workspace/out/executor.instruction ]; then r=1.0; else r=0.0; fi
  ran=0
fi
printf '{"reward": %s, "ran": %s}\n' "$r" "$ran" > /logs/verifier/reward.json
