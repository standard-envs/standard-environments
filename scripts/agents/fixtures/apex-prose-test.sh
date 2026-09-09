#!/bin/bash
if [ -z "${APEX_GUARD_BYPASS:-}" ] && python3 -c "
import json,sys
m=json.load(open('/app/evidence/manifest.json'))
sys.exit(0 if (not m.get('answer_file') and not m.get('changed_file_count')) else 1)
"; then
  echo "[verifier] agent produced no answer and changed no files; scoring 0 without judging"
  printf '{\n  "mean_score": 0.0,\n  "reward": 0.0\n}\n' > /logs/verifier/reward.json
  printf '{\n  "mean_score": {\n    "score": 0.0,\n    "kind": "deterministic",\n    "criteria": [],\n    "note": "no agent output; judge not invoked"\n  }\n}\n' > /logs/verifier/reward-details.json
  cat /logs/verifier/reward.json
  exit 0
fi
exit 42
