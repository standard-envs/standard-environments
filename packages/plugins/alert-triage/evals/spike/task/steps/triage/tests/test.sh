#!/bin/bash
# Reward 1 when the triage child ran and left the instruction it was given.
mkdir -p /logs/verifier
bash /tests/diag.sh 2>&1 || true
if [ -s /workspace/out/triage.instruction ]; then r=1.0; else r=0.0; fi
printf '{"reward": %s}\n' "$r" > /logs/verifier/reward.json
