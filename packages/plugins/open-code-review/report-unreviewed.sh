#!/usr/bin/env bash
# Names, in the job's log, each file Open Code Review left unreviewed and why, and puts a warning
# on the run when the review was not complete, so a partial review no longer reads as a full one.
# The job stays green. Run after the review step by .github/workflows/open-code-review.yml here and
# by action.yml in other repositories.
#
#   report-unreviewed.sh [RESULT]
#
# RESULT is the review's JSON, which the davidbzyk/open-code-review action writes to
# /tmp/ocr-result.json.
set -euo pipefail
python3 -P - "${1:-/tmp/ocr-result.json}" <<'EOF'
import json
import sys

path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        run = json.load(fh)
except (OSError, ValueError) as exc:
    print(f"::warning title=Open Code Review::no readable review result at {path}: {type(exc).__name__}")
    sys.exit(0)
failed = run.get("manifest", {}).get("coverage", {}).get("failed", [])
# Paths come from the pull request; json.dumps keeps one on its own line, so none starts a
# workflow command.
for item in failed:
    print(
        f"unreviewed: {json.dumps(item.get('path'))}"
        f" ({item.get('classification')}: {json.dumps(item.get('reason'))})"
    )
if run.get("status") != "complete" or failed:
    message = " ".join(str(run.get("message") or run.get("status")).split())
    print(f"::warning title=Open Code Review::{message}")
EOF
