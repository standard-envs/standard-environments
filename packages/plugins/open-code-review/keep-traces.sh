#!/usr/bin/env bash
# `keep-traces.sh OUT`: copy each session's trace from HOME into an emptied OUT with this job's
# credentials blanked. `keep-traces.sh --logins`, before the session, saves the logins it checks.
set -euo pipefail
order="$RUNNER_TEMP/open-code-review-order"
if [ "${1:-}" = --logins ]; then
  # A CLI may refresh its login during the review, while a trace still holds the one it was given.
  (umask 077 && python3 -P -c '
import json, shutil, sys
from pathlib import Path
order, home = Path(sys.argv[1]), Path(sys.argv[2])
for name in json.loads((order / "order.json").read_text(encoding="utf-8")).get("files") or []:
    (order / "logins" / name).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(home / name, order / "logins" / name)
' "$order" "$HOME") ||
    echo "::warning title=Open Code Review traces::the logins were not saved (exit $?), so no trace will be kept"
  exit 0
fi
# The upload takes all of OUT, and a session could have left files there.
rm -rf -- "$1"
PYTHONPATH="$RUNNER_TEMP/review-tool/code-review/src" python3 -P "$(dirname "$0")/keep_traces.py" "$1" "$HOME" \
  "$order" "$(dirname "$0")/agent-cli.toml" ||
  echo "::warning title=Open Code Review traces::keeping the traces stopped (exit $?); what was copied is still uploaded"
