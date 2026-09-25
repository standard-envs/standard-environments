"""Whether a ce-code-review receipt clears a branch's first push (CLAUDE.md Git rule 6).

Usage: review_receipt.py <receipt.json> <pushed-sha>; exits 1 with the reason."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REVIEW_MODEL = "claude-opus-5-5"
# P3 findings are suggestions; anything heavier is fixed and re-reviewed first.
# Deliberately no waiver: a finding shown invalid gets an explanation comment at
# the flagged code (CLAUDE.md Git rule 8), so the next review reads it and passes.
BLOCKING = frozenset({"P0", "P1", "P2"})


def refusal(receipt: Path, sha: str) -> str | None:
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"no readable review receipt at {receipt}"
    events = data if isinstance(data, list) else [data]
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "result"]
    if not results:
        return "the review never finished"
    final = results[-1]
    if final.get("subtype") != "success" or final.get("is_error") is not False:
        return "the review run failed"
    if not any(str(m).startswith(REVIEW_MODEL) for m in final.get("modelUsage") or {}):
        return f"the review did not run on {REVIEW_MODEL}"
    try:
        report = json.loads(final.get("result") or "")
    except ValueError:
        return "the review report is not JSON"
    if not isinstance(report, dict) or report.get("status") != "complete":
        return "the review did not complete"
    head = str((report.get("scope") or {}).get("head_sha") or "")
    if not head or not sha.startswith(head) and not head.startswith(sha):
        return f"the review covers {head or 'no commit'}, not {sha}"
    if report.get("verdict") == "Not ready":
        return "the review verdict is Not ready"
    blocking = [
        f
        for f in report.get("findings") or []
        if f.get("severity") in BLOCKING and not f.get("pre_existing")
    ]
    if blocking:
        return f"{len(blocking)} P0-P2 finding(s) remain; fix them and review again"
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    reason = refusal(Path(argv[1]), argv[2])
    if reason is None:
        return 0
    print(f"pre-push: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
