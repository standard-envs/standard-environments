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
PYTHONPATH="$RUNNER_TEMP/review-tool/code-review/src" python3 -P - "$1" "$HOME" "$order" \
  "$(dirname "$0")/agent-cli.toml" <<'EOF' ||
import json
import os
import re
import sys
import tomllib
from pathlib import Path

from review_core.ci.github import CredentialInOutput, _encodings, credentials

# A variable whose name says it holds a credential, in the order or inherited by the session.
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
BLANK = b"[credential removed]"


def warn(text):
    """One warning annotation on the run; the job stays green."""
    print(f"::warning title=Open Code Review traces::{' '.join(str(text).split())}")


out, home, order, table = (Path(arg) for arg in sys.argv[1:5])
# Each CLI's trace globs under HOME, as its agent-cli.toml row names them, and the fork's own.
sources = {name: row["traces"] for name, row in tomllib.loads(table.read_text(encoding="utf-8")).items()}
sources["open-code-review"] = [".opencodereview/sessions/**/*"]
try:
    facts = json.loads((order / "order.json").read_text(encoding="utf-8"))
    ordered = (order / "env-names").read_text(encoding="utf-8").split()
    # As order.py masks them: a sign-in's variables are all secret; an API-key pick's gateway
    # address and model name are not, and only its key variable is.
    named = [name for name in [*ordered, *os.environ] if SECRET_NAME.search(name)]
    names = (ordered if facts.get("credential") == "sign_in" else []) + named
    logins = [base / name for base in (order / "logins", home) for name in facts.get("files") or []]
    secrets = credentials(logins, names)
    # credentials() drops strings under 16 characters, its floor for a login file's ids and
    # modes; a variable named as a credential counts from 8, so `1` or `true` stay.
    secrets += [value for name in named if len(value := os.environ.get(name, "")) >= 8]
except (OSError, ValueError, AttributeError, CredentialInOutput) as exc:
    # Anyone with read access can download the artifact, so traces that went unchecked stay out.
    warn(f"no traces kept: this job's credentials could not be read ({type(exc).__name__})")
    sys.exit(0)
# Each credential in the forms the review poster checks (reversed, hex, base64 too), each also as a
# JSON string holds it; longest first, so a credential that contains another is blanked whole.
encoded = [e for s in secrets for e in _encodings(s)]
forms = {f for e in encoded for f in (e, json.dumps(e)[1:-1], json.dumps(e, ensure_ascii=False)[1:-1])}
needles = sorted((f.encode() for f in forms), key=len, reverse=True)
real = home.resolve()
kept = {}
for label, patterns in sources.items():
    for path in sorted({path for pattern in patterns for path in home.glob(pattern)}):
        rel = path.relative_to(home)
        # A link could point at a login elsewhere; only a file reached through no link is copied.
        if not path.is_file() or path.resolve() != real / rel:
            continue
        try:
            data = path.read_bytes()
            for needle in needles:
                data = data.replace(needle, BLANK)
            target = out / label / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            warn(f"{label} file {rel} not kept: {type(exc).__name__}")
            continue
        kept[label] = kept.get(label, 0) + 1
if kept:
    print("traces kept: " + ", ".join(f"{label} {n} file(s)" for label, n in kept.items()))
else:
    warn(f"no session trace was found under {', '.join(p for ps in sources.values() for p in ps)}")
EOF
  echo "::warning title=Open Code Review traces::keeping the traces stopped (exit $?); what was copied is still uploaded"
