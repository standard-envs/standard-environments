"""Run a Codex review or check first-push review receipts (CLAUDE.md Git rule 6).

Usage: codex [options], or <review-dir> <pushed-sha> <merge-base>; exits 1 with why."""

from __future__ import annotations

import argparse
import bisect
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

#: Claude sessions use Sonnet 5.5; prior Opus receipts remain valid.
REVIEW_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5")
#: An alert-triage actor's review through its own Sonnet 5.5 subagent (PR 1773).
AGENT_FORMAT = "agent-review-v1"
# The review writes "<sha> (merge-base ...)" or "<ref> (merge-base <sha>)".
_REF_BASE = re.compile(r"[^\s0-9a-f][^\s]* \(merge-base ([0-9a-f]{40})\)")
_NOT_JSON = object()
# An absolute path in a tool call's input or output, as a review names its run folder.
# No space is matched: the skill's run folders and this repo's .notes/scratch ones have
# none, as all 14 receipts saved on 2026-10-26 show.
_PATH = re.compile(r"/[\w.@/-]+")
# A fence opens and closes on a line of its own, so a ``` inside a string never ends it.
_FENCE = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", re.DOTALL | re.M)
# The built-in review's array may follow a fence in any language; only it reads these.
_ANY_FENCE = re.compile(r"^```[\w-]*[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", re.DOTALL | re.M)
# Or it opens a line and ends one, maybe over several, maybe in inline code; an
# array mid-sentence is prose.
_ARRAY_START = re.compile(r"^[ \t]*(`?)\[", re.M)
_DECODER = json.JSONDecoder()
_TICK_SLASH_OR_QUOTE = re.compile(r"[`\\\"]")
_TICKS = re.compile(r"`+")
# The review runs once and its findings are fixed after it (Git rule 8), so a
# receipt for any commit the push contains counts, whatever it found.


def reviewed_head(receipt: Path, base: str) -> tuple[str | None, str]:
    """The commit a receipt's completed review covers, or None and why not."""
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"no readable review receipt at {receipt}"
    if isinstance(data, dict) and data.get("format") == "codex-exec-review-v1":
        return _codex_reviewed_head(receipt, data, base)
    if isinstance(data, dict) and data.get("format") == AGENT_FORMAT:
        return _agent_reviewed_head(data, base)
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
    # A findings array names no base and `[]` is a clean review; a failed run is refused
    # above. A receipt catches a forgotten review and is no lock (--no-verify exists),
    # and a stale local main only widens the diff reviewed, so no base is required here.
    report = _report(final, events, receipt.stem)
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


def _codex_command(
    base: str, model: str, effort: str, instructions: str = ""
) -> list[str]:
    """Invoke an independent Codex CLI review with explicit model and reasoning."""
    command = [
        "codex",
        "exec",
        "--sandbox",
        "read-only",
        "review",
        "--base",
        base,
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--model",
        model,
        "--config",
        f'model_reasoning_effort="{effort}"',
    ]
    if instructions:
        command += [
            "--config",
            f"developer_instructions={json.dumps(instructions, ensure_ascii=False)}",
        ]
    return command


def _codex_completed(events: list[dict]) -> bool:
    """Require one native CLI thread, a final review message and a completed turn."""
    types = [event.get("type") for event in events]
    if (
        not types
        or types[0] != "thread.started"
        or types[-1] != "turn.completed"
        or types.count("thread.started") != 1
        or types.count("turn.started") != 1
        or types.count("turn.completed") != 1
        or any(kind in ("error", "turn.failed") for kind in types)
    ):
        return False
    started = types.index("turn.started")
    messages = [
        event.get("item")
        for event in events[started + 1 : -1]
        if event.get("type") == "item.completed"
    ]
    return (
        isinstance(events[0].get("thread_id"), str)
        and isinstance(events[-1].get("usage"), dict)
        and any(
            isinstance(item, dict)
            and item.get("type") == "agent_message"
            and isinstance(item.get("text"), str)
            and item["text"].strip()
            for item in messages
        )
    )


def _agent_reviewed_head(data: dict, base: str) -> tuple[str | None, str]:
    """An alert-triage actor's subagent review (`finish review`): rule 6's bar, read
    from the actor's own record of which model reviewed which commit."""
    head, model = data.get("head_sha"), str(data.get("model") or "")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        return None, "the review has no full reviewed commit SHA"
    if head == base:
        return None, "the review reviews no change: its head is the merge base"
    # Reviewed 2026-11-11 (PR 1773): a prefix match, as the Claude receipt's model
    # check above is, so a dated id (claude-sonnet-5-5-YYYYMMDD) counts; no lookalike
    # model exists.
    if not model.rpartition("/")[2].startswith(REVIEW_MODELS):
        return None, f"the review did not run on {' or '.join(REVIEW_MODELS)}"
    if data.get("status") != "complete" or not isinstance(data.get("findings"), list):
        return None, "the review did not complete"
    return head, ""


def _codex_reviewed_head(
    receipt: Path, data: dict, base: str
) -> tuple[str | None, str]:
    """Bind genuine CLI completion events to the recorded invocation and commits."""
    head, reviewed_base = data.get("head_sha"), data.get("base_sha")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        return None, "the Codex review has no full reviewed commit SHA"
    if head == base:
        return None, "the review reviews no change: its head is the merge base"
    if (
        not isinstance(reviewed_base, str)
        or not re.fullmatch(r"[0-9a-f]{40}", reviewed_base)
        or not base
        or not (reviewed_base == base or _contains(base, reviewed_base))
    ):
        return None, "the Codex review's base is not the merge base"
    model, effort = data.get("model"), data.get("reasoning_effort")
    # Legacy receipts omitted this field; new receipts require instructions.
    # Removing it from a new receipt still fails its recorded-command comparison.
    instructions = data.get("instructions", "")
    if (
        not isinstance(model, str)
        or not model.strip()
        or effort not in ("low", "medium", "high", "xhigh")
        or not isinstance(instructions, str)
        or ("instructions" in data and not instructions.strip())
        or data.get("command")
        != _codex_command(reviewed_base, model, effort, instructions)
    ):
        return None, "the receipt does not record a Codex review invocation"
    if data.get("exit_code") != 0:
        return None, "the Codex review run failed"
    name = data.get("events_file")
    if (
        not isinstance(name, str)
        or Path(name).name != name
        or not name.endswith(".codex.jsonl")
    ):
        return None, "the Codex transcript must be beside its receipt"
    try:
        raw = receipt.with_name(name).read_bytes()
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except (OSError, ValueError):
        return None, "the Codex transcript is missing or invalid"
    if hashlib.sha256(raw).hexdigest() != data.get("events_sha256"):
        return None, "the Codex transcript hash does not match its receipt"
    if not all(isinstance(event, dict) for event in events) or not _codex_completed(
        events
    ):
        return None, "the Codex review did not complete"
    return head, ""


def _git_output(*args: str) -> str:
    """Read checked Git state without printing credentials or environment values."""
    return subprocess.check_output(["git", *args], text=True).strip()


def run_codex_review(argv: list[str]) -> int:
    """Retain native CLI events and issue a receipt for an unchanged clean tree."""
    parser = argparse.ArgumentParser(description=run_codex_review.__doc__)
    parser.add_argument("--model", default="gpt-6.1-sol")
    parser.add_argument(
        "--effort", choices=("low", "medium", "high", "xhigh"), default="high"
    )
    parser.add_argument(
        "--instructions",
        default="",
        help="Explicit review instructions retained in the receipt",
    )
    args = parser.parse_args(argv)
    if not args.instructions.strip():
        print(
            "review: --instructions must contain the review workflow", file=sys.stderr
        )
        return 1
    if _git_output("status", "--porcelain"):
        print("review: commit all changes before reviewing", file=sys.stderr)
        return 1
    head = _git_output("rev-parse", "HEAD")
    base = _git_output("merge-base", "HEAD", "origin/main")
    if head == base:
        print("review: there are no branch changes to review", file=sys.stderr)
        return 1
    directory = Path(".review")
    directory.mkdir(exist_ok=True)
    receipt = directory / f"{head}.codex.json"
    receipt.unlink(missing_ok=True)
    events = directory / f"{head}.{uuid4().hex}.codex.jsonl"
    command = _codex_command(base, args.model, args.effort, args.instructions)
    with events.open("wb") as output:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output)
    if result.returncode != 0:
        print(f"review: Codex failed; raw events retained at {events}", file=sys.stderr)
        return 1
    if _git_output("rev-parse", "HEAD") != head or _git_output("status", "--porcelain"):
        print("review: tree changed during review; no receipt written", file=sys.stderr)
        return 1
    data = {
        "format": "codex-exec-review-v1",
        "head_sha": head,
        "base_sha": base,
        "model": args.model,
        "reasoning_effort": args.effort,
        "instructions": args.instructions,
        "command": command,
        "exit_code": result.returncode,
        "events_file": events.name,
        "events_sha256": hashlib.sha256(events.read_bytes()).hexdigest(),
    }
    reviewed, reason = _codex_reviewed_head(receipt, data, base)
    if reviewed is None:
        print(f"review: {reason}; raw events retained at {events}", file=sys.stderr)
        return 1
    pending = receipt.with_suffix(".pending")
    pending.write_text(json.dumps(data, indent=2) + "\n")
    pending.replace(receipt)
    print(f"review: receipt written to {receipt}")
    return 0


def _completed(report: dict) -> bool:
    """Whether the report says the review finished: complete, or ok with no findings."""
    status = report.get("status")
    return status == "complete" or (status == "ok" and report.get("findings") == [])


def _escape_end(text: str, index: int) -> int:
    """Past the backslash run at *index*, and past the backtick it escapes when the run
    is odd, since two backslashes escape each other (PR 2726 r3)."""
    end = index
    while text[end : end + 1] == "\\":
        end += 1
    # Review finding shown invalid (Devin, PR 2726 r4): the rest of a run after an
    # escaped backtick opens a span closing at a run of its own length, as CommonMark
    # does; markdown-it renders "\``x` y" as `<code>x</code> y.
    return end + ((end - index) % 2 == 1 and text[end : end + 1] == "`")


def _tick_end(text: str, index: int) -> tuple[int, int | None]:
    """Where the backtick run at *index* ends, and where its code span ends: at the next
    whole run of its length on its line, so a shorter run sits inside; None for none."""
    run = _TICKS.match(text, index)
    assert run is not None
    line_end = text.find("\n", run.end())
    close = re.compile(rf"(?<!`)`{{{len(run[0])}}}(?!`)").search(
        text, run.end(), len(text) if line_end < 0 else line_end
    )
    return run.end(), close and close.end()


def _string_end(text: str, index: int) -> int | None:
    """Past the double-quoted string opening at *index* when it closes on its line,
    skipping escaped characters; None when the line never closes it."""
    at = index + 1
    while at < len(text) and text[at] not in '"\n':
        at += 2 if text[at] == "\\" else 1
    return at + 1 if text[at : at + 1] == '"' else None


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Each inline code span in text, in order, as (start, end); an escaped backtick, a
    run its line never closes, or one in a string closed on its line opens none."""
    spans: list[tuple[int, int]] = []
    mark = _TICK_SLASH_OR_QUOTE.search(text)
    while mark:
        if mark[0] == "\\":
            index = _escape_end(text, mark.start())
        elif mark[0] == '"':
            index = _string_end(text, mark.start()) or mark.end()
        else:
            run_end, span_end = _tick_end(text, mark.start())
            if span_end is not None:
                spans.append((mark.start(), span_end))
            index = span_end or run_end
        mark = _TICK_SLASH_OR_QUOTE.search(text, index)
    return spans


def _span_end(text: str, start: int, codes: list[tuple[int, int]]) -> int | None:
    """Where the `[` at *start* closes, counting brackets only in its own span of
    *codes*, skipping strings; None when nothing closes it, so it hides nothing."""
    at = bisect.bisect_right(codes, (start, len(text))) - 1
    home = at >= 0 and start < codes[at][1]
    # A quoted `[` closes inside its own code span; a bare one finds and skips each code
    # span outside strings as it walks, so a backtick in a string pairs with none.
    stop = codes[at][1] if home else len(text)
    depth, quoted, index = 0, False, start
    while index < stop:
        char = text[index]
        if quoted:
            index += char == "\\"  # an escaped character never closes the string
            quoted = char != '"'
        elif char == '"':
            quoted = True
        elif not home and char == "\\":
            index = _escape_end(text, index)
            continue
        elif not home and char == "`":
            run_end, span_end = _tick_end(text, index)
            index = span_end or run_end
            continue
        elif char in "[]":
            depth += 1 if char == "[" else -1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _findings_array(text: str) -> list | None:
    """The built-in `/review` findings array in text, maybe empty: all of it, else the
    newest fence or line-bounded array holding one. The receipt's name binds it."""
    try:
        return _as_findings(json.loads(text))
    except ValueError:
        pass
    spans: list[tuple[int, object]] = []
    for fence in _ANY_FENCE.finditer(text):
        try:
            spans.append((fence.end(), json.loads(fence[1])))
        except ValueError:
            continue
    # Review finding shown invalid (PR 2712 r5): an example array in prose reads as
    # a report, since Git rule 6 allows prose around one and text cannot tell the two
    # apart; the newest array wins, so a real report after an example is the one read.
    starts = {start.end() - 1: start[1] for start in _ARRAY_START.finditer(text)}
    codes = _code_spans(text)
    read_to = 0
    for bracket in re.finditer(r"\[", text):  # each that decodes marks its span read
        if bracket.start() < read_to:  # inside an array already read, so part of it
            continue
        try:
            value, end = _DECODER.raw_decode(text, bracket.start())
        except (
            ValueError
        ):  # a bracketed span that is not JSON still holds what it holds
            read_to = _span_end(text, bracket.start(), codes) or read_to
            continue
        read_to = end
        tick = starts.get(bracket.start())
        if tick is not None and text[end:].split("\n", 1)[0].strip(" \t\r") == tick:
            spans.append((end, value))
    for _, value in sorted(spans, key=lambda span: span[0], reverse=True):
        if (findings := _as_findings(value)) is not None:  # a later `[1]` hides nothing
            return findings
    return None


def _is_json(text: str) -> bool:
    """True when all of text is one JSON value, so it is no prose (PR 2712 r2)."""
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _as_findings(value: object) -> list | None:
    """The value when it is a list of findings, each with a file, line and summary."""
    findings = isinstance(value, list) and all(
        isinstance(item, dict) and {"file", "line", "summary"} <= item.keys()
        for item in value
    )
    return value if findings and isinstance(value, list) else None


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


def _report(final: dict, events: list, name: str) -> dict | None:
    """The result's JSON report, else the session's own latest JSON message, else its
    run folder's review.json (a review can end on prose); never a subagent's."""
    result = str(final.get("result") or "")
    stated = _json(result)
    if isinstance(stated, dict) and stated:  # a `{}` in prose (PR 2325) is no report
        return stated
    if (findings := _findings_array(result)) is not None:
        return {"status": "complete", "findings": findings}
    if stated is not _NOT_JSON and (stated != {} or _is_json(result)):  # else prose
        return stated if isinstance(stated, dict) and stated else None
    texts = [
        str(block.get("text") or "")
        for event in reversed(events)
        if isinstance(event, dict)
        and event.get("type") == "assistant"
        and event.get("parent_tool_use_id") is None
        for block in reversed((event.get("message") or {}).get("content") or [])
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    for text in texts:  # newest first, so an earlier `[]` never hides later findings
        report = _json(text)
        # A `{}` in prose hides no older array; a message of only `{}` is the report.
        if isinstance(report, dict) and (report or _is_json(text)):
            return report
        if (findings := _findings_array(text)) is not None:
            return {"status": "complete", "findings": findings}
    return _run_folder_report(events, name)


def _run_folder_report(events: list, name: str) -> dict | None:
    """The review.json in a run folder the session's own tool calls name, if it reviews
    the commit the receipt is named for: a background report leaf returns off-stream."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", name):
        return None
    for event in reversed(events):
        if not isinstance(event, dict) or event.get("parent_tool_use_id") is not None:
            continue
        content = (event.get("message") or {}).get("content")
        for block in reversed(content if isinstance(content, list) else []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                text = json.dumps(block.get("input"))
            elif block.get("type") == "tool_result":
                text = json.dumps(block.get("content"))
            else:
                continue
            # Any folder the session names counts: the gate catches a missing
            # review, and an author can push --no-verify, so planting one gains nothing.
            for folder in reversed(_PATH.findall(text)):
                try:
                    path = (
                        Path(folder.rstrip(".").removesuffix("/review.json"))
                        / "review.json"
                    )
                    report = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                scope = report.get("scope") if isinstance(report, dict) else None
                if isinstance(scope, dict) and str(scope.get("head_sha")).startswith(
                    name
                ):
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


def _is_markdown(path: str) -> bool:
    """Whether a path is Markdown, which needs no review (CLAUDE.md Git rule 6)."""
    return path.endswith(".md")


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
    return changed.returncode == 0 and bool(paths) and all(map(_is_markdown, paths))


def _git_config(key: str) -> str:
    """Read one git config value, empty when it is unset."""
    found = subprocess.run(
        ["git", "config", "--get", key], capture_output=True, text=True
    )
    return found.stdout.strip()


def _symbolic_head() -> str:
    """Name the branch HEAD points at, empty when HEAD is detached."""
    found = subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True
    )
    return found.stdout.strip()


# Review (pre-push), shown invalid: a deleted parent's unpruned tracking ref is trusted
# as last fetched. Checking the remote would add a refusal, which Code rule 14 leaves to
# the principal, and the receipt catches a forgotten review rather than locking a push.
def _stacked_base(local_ref: str | None, remote: str | None) -> str | None:
    """Name the remote branch a first push is stacked on: gh-merge-base, else an
    upstream that names another branch on the pushed remote."""
    if local_ref == "HEAD":
        local_ref = _symbolic_head()
    if not local_ref or not remote or not local_ref.startswith("refs/heads/"):
        return None
    branch = local_ref.removeprefix("refs/heads/")
    parent = _git_config(f"branch.{branch}.gh-merge-base")
    if not parent and _git_config(f"branch.{branch}.remote") == remote:
        parent = _git_config(f"branch.{branch}.merge").removeprefix("refs/heads/")
    return f"refs/remotes/{remote}/{parent}" if parent and parent != branch else None


def _merge_base(head: str, main: str) -> str:
    """Find the reviewed head's own merge base with the push's remote main."""
    return subprocess.run(
        ["git", "merge-base", head, main], check=True, capture_output=True, text=True
    ).stdout.strip()


def _review_diffs(base: str, head: str) -> dict[str, tuple[str, str, str, bytes]]:
    """Get path, mode and exact patch bytes for each change, without rename guesses."""
    raw = subprocess.run(
        ["git", "diff", "--raw", "--no-renames", "-z", base, head],
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    result = {}
    for index in range(0, len(raw) - 1, 2):
        old_mode, new_mode, _, _, status = raw[index].decode("ascii").split()
        path = os.fsdecode(raw[index + 1])
        patch = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "diff",
                "--binary",
                "--full-index",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "-U3",
                base,
                head,
                "--",
                path,
            ],
            check=True,
            capture_output=True,
        ).stdout
        result[path] = (status, old_mode.removeprefix(":"), new_mode, patch)
    return result


def _generated_trees() -> dict[str, str]:
    """Read generator ownership from the selector's existing registry."""
    try:
        from run_touched_tests import GENERATED_TREES
    except ModuleNotFoundError:
        from scripts.run_touched_tests import GENERATED_TREES
    return GENERATED_TREES


def _selected_tests(
    sha: str, manifest: Path | None, classifier: Path | None
) -> set[str]:
    """Read the selector's targets for this exact pushed head, else exempt nothing."""
    # Review (STA-438): an old shared hook supplies no manifest; the first push uses
    # its reviewed head, and the rebased exception starts after that hook is updated.
    if manifest is None or classifier is None:
        return set()
    result = subprocess.run(
        [sys.executable, str(classifier), "--selected-tests", sha, str(manifest)],
        check=True,
        capture_output=True,
        text=True,
    )
    selected = json.loads(result.stdout)
    if not isinstance(selected, list) or not all(
        isinstance(path, str) for path in selected
    ):
        raise ValueError("invalid selected tests")
    return set(selected)


def _patch_id(patch: bytes) -> bytes:
    """Ignore hunk offsets while retaining every byte of handwritten text."""
    result = subprocess.run(
        ["git", "patch-id", "--verbatim"], input=patch, check=True, capture_output=True
    ).stdout.split()
    if not result:
        raise ValueError("no patch ID")
    return result[0]


#: Each path's status, old and new mode and patch bytes, as `_review_diffs` reads them.
Diffs = dict[str, tuple[str, str, str, bytes]]


def _commits(base: str, head: str) -> list[str] | None:
    """List base..head oldest first, or None when the range holds a merge."""
    rows = subprocess.run(
        ["git", "rev-list", "--reverse", "--parents", f"{base}..{head}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\n")
    parents = [row.split() for row in rows if row]
    return None if any(len(row) != 2 for row in parents) else [r[0] for r in parents]


def _series(base: str, head: str) -> list[tuple[str, Diffs]] | None:
    """Each commit in base..head with its own diff, dropping Markdown-only commits."""
    commits = _commits(base, head)
    if commits is None:
        return None
    diffs = [(commit, _review_diffs(f"{commit}^", commit)) for commit in commits]
    return [(c, d) for c, d in diffs if not all(map(_is_markdown, d))]


def _same_edits(old: Diffs, new: Diffs, selected: Callable[[], set[str]]) -> bool:
    """Whether two diffs make the same edits outside Markdown and selected generator
    output."""
    generated = _generated_trees()
    for path in old.keys() | new.keys():
        if _is_markdown(path):
            continue
        before, after = old.get(path), new.get(path)
        if before is not None and after is not None and before[:3] == after[:3]:
            first, second = before[3], after[3]
            if first == second:
                continue
            # Review (#3562): conflict resolution can move an edit between identical
            # three-line contexts without changing its patch ID or being noticed.
            if b"GIT binary patch\n" not in first + second and _patch_id(
                first
            ) == _patch_id(second):
                continue
        owner = next(
            (test for tree, test in generated.items() if path.startswith(tree)),
            None,
        )
        if owner is None or owner not in selected():
            return False
    return True


def _squashed_review_matches(
    reviewed_base: str,
    base: str,
    reviewed: list[tuple[str, Diffs]],
    pushed: list[tuple[str, Diffs]],
    stacked: str | None,
    selected: Callable[[], set[str]],
) -> bool:
    """Match a reviewed parent prefix on main, then the remaining child in the push."""
    if not _contains(base, reviewed_base):
        return False
    for split in range(1, len(reviewed)):
        matched = split
        for commit, diffs in pushed:
            if matched < len(reviewed) and _same_edits(
                reviewed[matched][1], diffs, selected
            ):
                matched += 1
            elif matched < len(reviewed) and not (
                stacked and _contains(stacked, commit)
            ):
                break
        if matched != len(reviewed):
            continue
        parent = _review_diffs(reviewed_base, reviewed[split - 1][0])
        if not any(not _is_markdown(path) for path in parent):
            continue
        # Review: after rebase the hook's base contains the squash; without rebase,
        # the reviewed head stays in the push and the earlier check accepts it.
        rows = subprocess.run(
            [
                "git",
                "rev-list",
                "--first-parent",
                "--parents",
                f"{reviewed_base}..{base}",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        for row in rows:
            fields = row.split()
            if len(fields) != 2:
                continue
            commit = fields[0]
            landed = _review_diffs(f"{commit}^", commit)
            if _same_edits(parent, landed, set):
                return True
    return False


def _rebased_review_matches(
    head: str,
    sha: str,
    base: str,
    main: str,
    manifest: Path | None,
    classifier: Path | None,
    stacked: str | None = None,
    series: Callable[[str, str], list[tuple[str, Diffs]] | None] = _series,
) -> bool:
    """Match the reviewed edits as a whole, else commit by commit in order (STA-476)."""
    try:
        reviewed_base = _merge_base(head, main)
        if not reviewed_base or reviewed_base == head:
            return False
        old = _review_diffs(reviewed_base, head)
        new = _review_diffs(base, sha)
        if not old or not new:
            return False
        selected = functools.cache(
            functools.partial(_selected_tests, sha, manifest, classifier)
        )
        # Review (PR 3597), shown invalid: only the commit match below refuses a merge.
        # Equal net edits mean a merge brought in nothing unreviewed, and refusing it
        # here would add a refusal that Code rule 14 leaves to the principal.
        if _same_edits(old, new, selected):
            return True
        reviewed, pushed = series(reviewed_base, head), series(base, sha)
        if not reviewed or pushed is None:
            return False
        matched = 0
        for commit, diffs in pushed:
            if matched < len(reviewed) and _same_edits(
                reviewed[matched][1], diffs, selected
            ):
                matched += 1
            # A later fix or a stacked parent's commit. Review (PR 3597), shown invalid:
            # the parent's commits answer to its own receipt or skipped-check record, a
            # writer who can skip that can skip this hook too (TM-24), and requiring
            # receipts here is a refusal Code rule 14 leaves to the principal.
            elif matched < len(reviewed) and not (
                stacked and _contains(stacked, commit)
            ):
                break
        if matched == len(reviewed):
            return True
        return _squashed_review_matches(
            reviewed_base, base, reviewed, pushed, stacked, selected
        )
    except (ImportError, OSError, subprocess.SubprocessError, ValueError):
        return False


def refusal(
    review_dir: Path,
    sha: str,
    base: str,
    main: str = "origin/main",
    manifest: Path | None = None,
    classifier: Path | None = None,
    stacked: str | None = None,
) -> str | None:
    """Explain why no completed review covers the pushed changes, if any."""
    if _markdown_only(sha, base):
        return None
    receipts = sorted(review_dir.glob("*.json"))
    if not receipts:
        return f"no readable review receipt in {review_dir}"
    reasons = []
    # Every receipt that falls back to commits reads the same pushed series once.
    series = functools.cache(_series)
    for receipt in receipts:
        head, why = reviewed_head(receipt, base)
        if head is not None and _contains(sha, head) and not _contains(base, head):
            return None
        if (
            head is not None
            and not _contains(base, head)
            and _rebased_review_matches(
                head, sha, base, main, manifest, classifier, stacked, series
            )
        ):
            return None
        if head is not None and not why:
            why = f"{head} is not in this push or is not ahead of the merge base"
        reasons.append(f"{receipt.name}: {why}")
    return "no review receipt covers this push (" + "; ".join(reasons) + ")"


def main(argv: list[str]) -> int:
    """Run the native review command or validate receipts for the pre-push hook."""
    if len(argv) > 1 and argv[1] == "codex":
        return run_codex_review(argv[2:])
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    manifest = os.environ.get("GE_REVIEW_MANIFEST")
    classifier = os.environ.get("GE_REVIEW_CLASSIFIER")
    reason = refusal(
        Path(argv[1]),
        argv[2],
        argv[3],
        os.environ.get("GE_REVIEW_MAIN", "origin/main"),
        Path(manifest) if manifest else None,
        Path(classifier) if classifier else None,
        _stacked_base(
            os.environ.get("GE_REVIEW_LOCAL_REF"), os.environ.get("GE_REVIEW_REMOTE")
        ),
    )
    if reason is None:
        return 0
    print(f"pre-push: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
