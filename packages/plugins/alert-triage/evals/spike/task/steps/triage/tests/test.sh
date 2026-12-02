#!/bin/bash
# Reward 1 when the router sent this step to the triage child, whichever child that was.
mkdir -p /logs/verifier
bash /tests/diag.sh 2>&1 || true
if grep -q '"step": "triage"' /logs/agent/router.jsonl 2>/dev/null; then r=1.0; else r=0.0; fi
printf '{"reward": %s}\n' "$r" > /logs/verifier/reward.json
