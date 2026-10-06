"""Whether a ce-code-review receipt clears a branch's first push (CLAUDE.md Git rule 6).

Usage: review_receipt.py <review-dir> <pushed-sha> <merge-base>; exits 1 with why."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

#: Git rule 6 reviews on Sonnet 5.5; an earlier Opus 5.5 receipt still counts.
REVIEW_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5")
# The review writes "<sha> (merge-base ...)" or "<ref> (merge-base <sha>)".
_REF_BASE = re.compile(r"[^\s0-9a-f][^\s]* \(merge-base ([0-9a-f]{40})\)")
_NOT_JSON = object()
# A fence opens and closes on a line of its own, so a ``` inside a string never ends it.
_FENCE = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", re.DOTALL | re.M)
# The review runs once and its findings are fixed after it (Git rule 8), so a
# receipt for any commit the push contains counts, whatever it found.


def reviewed_head(receipt: Path, base: str) -> tuple[str | None, str]:
    """The commit a receipt's completed review covers, or None and why not."""
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"no readable review receipt at {receipt}"
    events = data if isinstance(data, list) else [data]
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "result"]
    if not results:
        return None, "the review never finished"
    final = results[-1]
    if final.get("subtype") != "success" or final.get("is_error") is not False:
        return None, "the review run failed"
    used = [str(m) for m in final.get("modelUsage") or {}]
    if not any(m.startswith(REVIEW_MODELS) for m in used):
        return None, f"the review did not run on {' or '.join(REVIEW_MODELS)}"
    report = _report(final, events)
    if report is None:
        return None, "the review report is not JSON"
    if not _completed(report):
        return None, "the review did not complete"
    scope = report.get("scope")
    scope = scope if isinstance(scope, dict) else {}  # the skill may write prose
    # No scope.head_sha: the receipt is named for the commit it reviewed (Git rule 6).
    head = _full_sha(str(scope.get("head_sha") or receipt.stem))
    if len(head) != 40:
        return None, f"the review covers {head or 'no commit'}, not a full commit SHA"
    if head == base:
        return None, "the review reviews no change: its head is the merge base"
    # A prose-scope report binds only through its file name, as Git rule 6 names it;
    # the push check (in the push, not on main) is what limits such a receipt.
    if not (scope.get("head_sha") or scope.get("base")):
        return head, ""
    named = str(scope.get("base") or "")
    ref_base = _REF_BASE.fullmatch(named)
    reviewed = {(named.split() or [""])[0], ref_base[1] if ref_base else ""}
    shas = {sha for sha in reviewed if re.fullmatch(r"[0-9a-f]{40}", sha)}
    # Merging main into the branch moves the merge base past the one review's base.
    if not base or not any(sha == base or _contains(base, sha) for sha in shas):
        return None, (
            f"the review's base {scope.get('base')!r} is not the merge base {base!r}"
        )
    return head, ""


def _completed(report: dict) -> bool:
    """Whether the report says the review finished: complete, or ok with no findings."""
    status = report.get("status")
    return status == "complete" or (status == "ok" and report.get("findings") == [])


def _json(text: str) -> object:
    """The JSON in text: all of it, else the last fence, else the last bare object,
    each preferring one that sets a status; prose may surround it. Else _NOT_JSON."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    objects: list[dict] = []
    for fenced in _FENCE.finditer(text):
        try:
            value = json.loads(fenced[1])
        except ValueError:
            continue
        if isinstance(value, dict):
            objects.append(value)
    objects = objects or _bare_objects(text)
    stated = [value for value in objects if value.get("status")]
    return (stated or objects)[-1] if objects else _NOT_JSON


def _bare_objects(text: str) -> list[dict]:
    """Each outermost brace or bracket span in prose that parses as an object, in
    order; an object in an array or in a span that does not parse never counts."""
    objects: list[dict] = []
    depth, start, in_string, escaped = 0, 0, False, False
    for index, char in enumerate(text):
        if in_string:
            escaped, in_string = (
                (False, True) if escaped else (char == "\\", char != '"')
            )
        elif char == '"' and depth:
            in_string = True
        elif char in "{[":
            depth, start = depth + 1, index if depth == 0 else start
        elif char in "}]" and depth:
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(text[start : index + 1])
                except ValueError:
                    continue
                if isinstance(value, dict):
                    objects.append(value)
    return objects


def _report(final: dict, events: list) -> dict | None:
    """The result's JSON report, else the session's own latest JSON message: a review
    can end on a prose summary after emitting it. A subagent's message never counts."""
    stated = _json(str(final.get("result") or ""))
    if stated is not _NOT_JSON:  # else a prose summary: read the session's own messages
        return stated if isinstance(stated, dict) else None
    texts = [
        str(block.get("text") or "")
        for event in reversed(events)
        if isinstance(event, dict)
        and event.get("type") == "assistant"
        and event.get("parent_tool_use_id") is None
        for block in reversed((event.get("message") or {}).get("content") or [])
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    for text in texts:
        report = _json(text)
        if isinstance(report, dict):
            return report
    return None


def _full_sha(head: str) -> str:
    """A hex prefix that names exactly one commit, as its full SHA; else unchanged."""
    if len(head) == 40 or not re.fullmatch(r"[0-9a-f]{7,39}", head):
        return head
    resolved = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    return resolved.stdout.strip() if resolved.returncode == 0 else head


def _contains(sha: str, head: str) -> bool:
    ancestry = ["git", "merge-base", "--is-ancestor", head, sha]
    return subprocess.run(ancestry, capture_output=True).returncode == 0


def _markdown_only(sha: str, base: str) -> bool:
    """Whether every path the push changes since the merge base is Markdown."""
    if not base:
        return False
    changed = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, sha],
        capture_output=True,
        text=True,
    )
    paths = [path for path in changed.stdout.split("\0") if path]
    return (
        changed.returncode == 0
        and bool(paths)
        and all(path.endswith(".md") for path in paths)
    )


def refusal(review_dir: Path, sha: str, base: str) -> str | None:
    if _markdown_only(sha, base):
        return None
    receipts = sorted(review_dir.glob("*.json"))
    if not receipts:
        return f"no readable review receipt in {review_dir}"
    reasons = []
    for receipt in receipts:
        head, why = reviewed_head(receipt, base)
        if head is not None and _contains(sha, head) and not _contains(base, head):
            return None
        if head is not None and not why:
            why = f"{head} is not in this push or is not ahead of the merge base"
        reasons.append(f"{receipt.name}: {why}")
    return "no review receipt covers this push (" + "; ".join(reasons) + ")"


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
