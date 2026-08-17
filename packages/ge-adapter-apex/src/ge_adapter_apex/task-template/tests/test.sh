#!/bin/bash
# Grades the APEX rubric with rewardkit. Emits /logs/verifier/reward.json with:
#   rubric      - weighted mean of the binary criteria  (APEX "Mean score")
#   mean_score  - same value, named for the upstream metric
#   reward      - 1.0 only if every criterion passed    (APEX "Pass@1")
set -uo pipefail

mkdir -p /logs/verifier

rewardkit /tests \
    --workspace /app \
    --output /logs/verifier/reward.json
status=$?

if [ ! -s /logs/verifier/reward.json ]; then
    echo "rewardkit produced no reward.json (exit ${status})" >&2
    echo '{"reward": 0.0, "mean_score": 0.0, "rubric": 0.0}' > /logs/verifier/reward.json
    exit 1
fi

cat /logs/verifier/reward.json
exit $status
