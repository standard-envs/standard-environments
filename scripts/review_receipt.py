"""Whether a ce-code-review receipt clears a branch's first push (CLAUDE.md Git rule 6).

Usage: review_receipt.py <receipt.json> <pushed-sha> <merge-base>; exits 1 with why."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REVIEW_MODEL = "claude-opus-5-5"
# P3 findings are suggestions; no waiver: an invalid finding gets a note at the
# flagged code instead (CLAUDE.md Git rule 8), so the next review passes it.
BLOCKING = frozenset({"P0", "P1", "P2"})
SEVERITIES = BLOCKING | {"P3"}
READY = frozenset({"Ready to merge", "Ready with fixes"})


def refusal(receipt: Path, sha: str, base: str) -> str | None:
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
    scope = report.get("scope") or {}
    head = str(scope.get("head_sha") or "")
    if head != sha:
        return f"the review covers {head or 'no commit'}, not {sha}"
    if not base or str(scope.get("base") or "") != base:
        return f"the review's base {scope.get('base')!r} is not the merge base {base!r}"
    if report.get("verdict") not in READY:
        return f"the review verdict is {report.get('verdict')!r}"
    findings = report.get("findings")
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        return "the review report has no findings list"
    if any(
        f.get("severity") not in SEVERITIES
        or not isinstance(f.get("pre_existing", False), bool)
        for f in findings
    ):
        return "a finding has no P0-P3 severity or a non-boolean pre_existing"
    blocking = [
        f
        for f in findings
        if f.get("severity") in BLOCKING and not f.get("pre_existing")
    ]
    if blocking:
        return f"{len(blocking)} P0-P2 finding(s) remain; fix them and review again"
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    reason = refusal(Path(argv[1]), argv[2], argv[3])
    if reason is None:
        return 0
    print(f"pre-push: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
