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
import base64
import json
import os
import re
import sys
import tomllib
from pathlib import Path

from review_core.ci.guard import MIN_CREDENTIAL, CredentialInOutput, _encodings, _forms, _held_bare, credentials

# A variable whose name says it holds a credential, in the order or inherited by the session.
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
BLANK = b"[credential removed]"
# Go's json.Marshal, which the fork's session writer uses, escapes these three; Python's does not.
GO_ESCAPES = str.maketrans({"&": "\\u0026", "<": "\\u003c", ">": "\\u003e"})
# A JSON string escape, which the check reads back: `\u003c` as Go writes `<`, `\n` a line break.
JSON_ESCAPE = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/bfnrt]))')
SHORT_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def warn(text):
    """One warning annotation on the run; the job stays green."""
    print(f"::warning title=Open Code Review traces::{' '.join(str(text).split())}")


out, home, order, table = (Path(arg) for arg in sys.argv[1:5])
# Each CLI's trace globs under HOME, as its agent-cli.toml row names them, and the fork's own.
sources = {name: row["traces"] for name, row in tomllib.loads(table.read_text(encoding="utf-8")).items()}
sources["open-code-review"] = [".opencodereview/sessions/**/*"]
try:
    # Review (PR 2287), shown not to apply: the session can rewrite what this step reads, this
    # script included; the principal ruled on 2026-11-19 that sessions run with no sandbox, so
    # this blanking covers a credential an honest session prints by accident.
    facts = json.loads((order / "order.json").read_text(encoding="utf-8"))
    ordered = (order / "env-names").read_text(encoding="utf-8").split()
    # A sign-in's variables are all secret, as order.py masks them; of an API-key pick's, which
    # order.py masks none of, only those named as a credential are (a name rule of this script's own).
    named = [name for name in [*ordered, *os.environ] if SECRET_NAME.search(name)]
    names = (ordered if facts.get("credential") == "sign_in" else []) + named
    logins = [base / name for base in (order / "logins", home) for name in facts.get("files") or []]
    secrets = credentials(logins, names)
    # credentials() drops strings under 16 characters, its floor for a login file's ids and modes;
    # a variable's value is blanked at any length, as order.py masks it.
    secrets += [value for name in names if (value := os.environ.get(name, ""))]
except (OSError, ValueError, AttributeError, CredentialInOutput) as exc:
    # Anyone with read access can download the artifact, so traces that went unchecked stay out.
    warn(f"no traces kept: this job's credentials could not be read ({type(exc).__name__})")
    sys.exit(0)


def written_as(text):
    """`text` as a trace line holds it: as is, in a JSON string, and as Go's json.Marshal writes it."""
    strings = {text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}
    return strings | {s.translate(GO_ESCAPES) for s in strings}


# Each credential in the poster's forms, base64 below its 16-character floor too, and as a trace
# line holds each; longest first, so a credential that contains another is blanked whole.
encoded = {e for s in secrets for e in _encodings(s, floor=1)}
needles = sorted((f.encode() for e in encoded for f in written_as(e)), key=len, reverse=True)
checked = [e for e in encoded if len(e) >= MIN_CREDENTIAL]
B64_RUN = re.compile(rb"[A-Za-z0-9+/_-]{8,}={0,2}")
RAW = [s.encode() for s in secrets]


def holds_secret(run):
    """Whether `run`, read as base64 from its start, decodes to text that holds a credential."""
    body = run.rstrip(b"=").translate(bytes.maketrans(b"-_", b"+/"))
    body = body[: len(body) - (len(body) % 4 == 1)]
    try:
        text = base64.b64decode(body + b"=" * (-len(body) % 4)).decode("utf-8")
    except ValueError:
        return False
    return all(c.isprintable() or c.isspace() for c in text) and any(r in text.encode() for r in RAW)


# Readings, over twice the most in 400 local Claude Code and Codex sessions (7, 2026-11-20); a
# crafted run of backslash escapes reveals one escape per reading, so a deeper file is left out.
ESCAPE_LEVELS = 16


class TooDeep(Exception):
    """A text whose JSON escapes still change after ESCAPE_LEVELS readings."""


def escape_levels(text):
    """`text`, then each of up to ESCAPE_LEVELS readings of its JSON escapes, holding only the
    current one; a surrogate pair (`\\ud83d\\udc96`) is read as the one character it writes."""
    view = text
    for _ in range(ESCAPE_LEVELS + 1):
        yield view
        if (read := JSON_ESCAPE.sub(read_escape, view)) == view:
            return
        view = read.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
    raise TooDeep


def read_escape(match):
    """The character one JSON string escape writes."""
    return chr(int(match[1], 16)) if match[1] else SHORT_ESCAPES.get(match[2], match[2])


def holds_credential(text):
    """Whether `text`, at any level of its JSON escapes, holds a credential of 16 characters or
    more (shorter ones match by chance) without backslashes and whitespace, or bare of marks."""
    for view in escape_levels(text):
        if any(e in form for form in _forms(view) for e in checked) or _held_bare([view], checked):
            return True
    return False


# Review (PR 2287), shown not to apply: forms beyond the poster's and the JSON ones (percent
# encoding, upper-case hex) need a session that re-encodes a credential on purpose, and it has
# the network anyway (the principal's 2026-11-19 ruling: sessions run with no sandbox).
real = home.resolve()
kept = {}
for label, patterns in sources.items():
    for path in sorted({path for pattern in patterns for path in home.glob(pattern)}):
        rel = path.relative_to(home)
        # A link could point at a login elsewhere; only a file reached through no link is copied.
        if path.resolve() != real / rel:
            warn(f"{label} file {rel} not kept: reached through a link")
            continue
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
            # A NUL stands for each blanked run until the end, so a short needle cannot match
            # inside the replacement text.
            for needle in needles:
                data = data.replace(needle, b"\0")
            # A short credential base64-encoded with its neighbours (`Basic` + `user:pw`) gives no
            # run of its own, so a run that decodes to text holding one goes whole.
            data = B64_RUN.sub(lambda m: b"\0" if holds_secret(m.group()) else m.group(), data)
            text = data.replace(b"\0", b"").decode("utf-8", errors="replace")
            if holds_credential(text):
                warn(f"{label} file {rel} not kept: it holds a credential")
                continue
            target = out / label / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data.replace(b"\0", BLANK))
        except TooDeep:
            warn(f"{label} file {rel} not kept: its JSON escapes nest over {ESCAPE_LEVELS} levels")
            continue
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
