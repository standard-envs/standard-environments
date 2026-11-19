#!/usr/bin/env bash
# `keep-traces.sh OUT`: copy each review session's trace from HOME into OUT for upload, with every
# credential this job holds blanked. A trace holds each turn, its tool calls and its token counts,
# which the review result does not carry. Needs RUNNER_TEMP; never fails the job.
set -euo pipefail
PYTHONPATH="$RUNNER_TEMP/review-tool/code-review/src" python3 -P - "$1" "$HOME" \
  "$RUNNER_TEMP/open-code-review-order" <<'EOF'
import json
import sys
from pathlib import Path

from review_core.ci.github import CredentialInOutput, credentials

# Where each CLI writes a session's turns, under the HOME the session ran with.
SOURCES = {
    "claude-code": ".claude/projects",
    "codex": ".codex/sessions",
    "open-code-review": ".opencodereview/sessions",
}
BLANK = b"[credential removed]"


def warn(text):
    """One warning annotation on the run; the job stays green."""
    print(f"::warning title=Open Code Review traces::{' '.join(str(text).split())}")


out, home, order = (Path(arg) for arg in sys.argv[1:4])
try:
    facts = json.loads((order / "order.json").read_text(encoding="utf-8"))
    names = [*(order / "env-names").read_text(encoding="utf-8").split(), "GITHUB_TOKEN"]
    logins = [home / name for name in facts.get("files") or []]
    secrets = credentials(logins, names)
except (OSError, ValueError, AttributeError, CredentialInOutput) as exc:
    # Anyone with read access can download the artifact, so traces that went unchecked stay out.
    warn(f"no traces kept: this job's credentials could not be read ({type(exc).__name__})")
    sys.exit(0)
# Longest first, so a credential that contains another is blanked whole.
needles = sorted({s.encode() for s in secrets}, key=len, reverse=True)
kept = {}
for label, folder in SOURCES.items():
    root = home / folder
    if not root.is_dir() or root.is_symlink():
        continue
    for path in sorted(root.rglob("*")):
        # A link could point at a login outside the folder; only the CLI's own files are copied.
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        for needle in needles:
            data = data.replace(needle, BLANK)
        target = out / label / path.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        kept[label] = kept.get(label, 0) + 1
if kept:
    print("traces kept: " + ", ".join(f"{label} {n} file(s)" for label, n in kept.items()))
else:
    warn(f"no session trace was found under {', '.join(SOURCES.values())}")
EOF
