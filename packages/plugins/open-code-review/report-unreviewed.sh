#!/usr/bin/env bash
# `report-unreviewed.sh [RESULT]`: name each file Open Code Review left unreviewed and warn on the
# run when its review (RESULT, by default the fork's /tmp/ocr-result.json) was not complete.
set -euo pipefail
python3 -P - "${1:-/tmp/ocr-result.json}" <<'EOF'
import json
import sys


def warn(text):
    """One warning annotation on the run; the job stays green."""
    print(f"::warning title=Open Code Review::{' '.join(str(text).split())}")


path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        run = json.load(fh)
except (OSError, ValueError) as exc:
    warn(f"no readable review result at {path}: {type(exc).__name__}")
    sys.exit(0)
if not isinstance(run, dict):
    warn(f"the review result at {path} is not a JSON object")
    sys.exit(0)
manifest = run.get("manifest")
coverage = manifest.get("coverage") if isinstance(manifest, dict) else None
listed = coverage.get("failed") if isinstance(coverage, dict) else None
failed = listed if isinstance(listed, list) else []
# Paths come from the pull request and a malformed result can hold anything, so no field may
# break the line and start a workflow command: text goes through json.dumps, a class is one word.
for item in failed:
    item = item if isinstance(item, dict) else {"path": item}
    kind = item.get("classification")
    kind = kind if isinstance(kind, str) and kind.isidentifier() else "unclassified"
    print(f"unreviewed: {json.dumps(item.get('path'))} ({kind}: {json.dumps(item.get('reason'))})")
if run.get("status") != "complete" or failed:
    warn(run.get("message") or f"the review ended with status {json.dumps(run.get('status'))}")
elif not isinstance(listed, list):
    # The fork always lists failed files on a complete result, so a missing list is unknown coverage.
    warn(f"the review at {path} says complete but lists no manifest.coverage.failed")
EOF
