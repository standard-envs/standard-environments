#!/usr/bin/env bash
# `keep-traces.sh OUT`: copy each review session's trace from HOME into OUT for upload, with every
# credential this job holds blanked. A trace holds each turn, its tool calls and its token counts,
# which the review result does not carry. Needs RUNNER_TEMP; never fails the job.
set -euo pipefail
PYTHONPATH="$RUNNER_TEMP/review-tool/code-review/src" python3 -P - "$1" "$HOME" \
  "$RUNNER_TEMP/open-code-review-order" <<'EOF' ||
import json
import os
import re
import sys
from pathlib import Path

from review_core.ci.github import CredentialInOutput, credentials

# Where each CLI writes a session's turns, under the HOME the session ran with: Claude Code's
# transcripts, Codex's rollouts, agy's `brain` (the folder rollout.py reads for its activity) and
# the fork's own session files (its internal/session/list.go).
SOURCES = {
    "claude-code": ".claude/projects",
    "codex": ".codex/sessions",
    "antigravity-cli": ".gemini/antigravity-cli/brain",
    "open-code-review": ".opencodereview/sessions",
}
# A variable whose name says it holds a credential, in the order or inherited by the session.
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
BLANK = b"[credential removed]"


def warn(text):
    """One warning annotation on the run; the job stays green."""
    print(f"::warning title=Open Code Review traces::{' '.join(str(text).split())}")


out, home, order = (Path(arg) for arg in sys.argv[1:4])
try:
    facts = json.loads((order / "order.json").read_text(encoding="utf-8"))
    ordered = (order / "env-names").read_text(encoding="utf-8").split()
    # As order.py masks them: a sign-in's variables are all secret; an API-key pick's gateway
    # address and model name are not, and only its key variable is.
    named = [name for name in [*ordered, *os.environ] if SECRET_NAME.search(name)]
    names = (ordered if facts.get("credential") == "sign_in" else []) + named
    logins = [home / name for name in facts.get("files") or []]
    secrets = credentials(logins, names)
    # credentials() drops strings under 16 characters, its floor for a login file's ids and
    # modes; a variable named as a credential counts from 8, so `1` or `true` stay.
    secrets += [value for name in named if len(value := os.environ.get(name, "")) >= 8]
except (OSError, ValueError, AttributeError, CredentialInOutput) as exc:
    # Anyone with read access can download the artifact, so traces that went unchecked stay out.
    warn(f"no traces kept: this job's credentials could not be read ({type(exc).__name__})")
    sys.exit(0)
# Each credential as written and as a JSON string holds it; longest first, so a credential that
# contains another is blanked whole.
forms = {f for s in secrets for f in (s, json.dumps(s)[1:-1], json.dumps(s, ensure_ascii=False)[1:-1])}
needles = sorted((f.encode() for f in forms), key=len, reverse=True)
kept = {}
for label, folder in SOURCES.items():
    root = home / folder
    if not root.is_dir() or root.is_symlink():
        continue
    for path in sorted(root.rglob("*")):
        # A link could point at a login outside the folder; only the CLI's own files are copied.
        if path.is_symlink() or not path.is_file():
            continue
        target = out / label / path.relative_to(root)
        try:
            data = path.read_bytes()
            for needle in needles:
                data = data.replace(needle, BLANK)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            warn(f"{label} file {path.relative_to(root)} not kept: {type(exc).__name__}")
            continue
        kept[label] = kept.get(label, 0) + 1
if kept:
    print("traces kept: " + ", ".join(f"{label} {n} file(s)" for label, n in kept.items()))
else:
    warn(f"no session trace was found under {', '.join(SOURCES.values())}")
EOF
  echo "::warning title=Open Code Review traces::keeping the traces stopped (exit $?); what was copied is still uploaded"
