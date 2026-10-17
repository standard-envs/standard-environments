"""Poll GitHub read-only and emit compact JSONL alerts without an agent loop."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

BOT = "chatgpt-codex-connector[bot]"
APP = "chatgpt-codex-connector"
SUMMARY = re.compile(r"<!-- codex-review-state:v1 (.*?) -->", re.DOTALL)
QUOTA_NOTICE_PREFIXES = (
    "Codex usage limits have been reached for code reviews.",
    "The account paying for this security review has reached its Codex usage limits.",
)
REVIEW_FINDINGS = re.compile(r"(?im)^\s*#{1,6}\s+findings?\b")


def is_quota_notice(body: str) -> bool:
    """Recognize the standalone Codex exhaustion notices used by review bots."""
    return body.lstrip().startswith(
        QUOTA_NOTICE_PREFIXES
    ) and not REVIEW_FINDINGS.search(body)


def api(endpoint: str, deadline: float, *, pages: bool = False) -> Any:
    """Read an endpoint, including every page, within the watcher's deadline."""
    command = ["gh", "api", "--method", "GET", endpoint]
    if pages:
        command += ["--paginate", "--slurp"]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("watch deadline reached")
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=min(30, remaining)
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[:500] or "gh api failed")
    return json.loads(result.stdout)


def snapshot(repo: str, number: int, deadline: float) -> dict:
    """Collect comments, reviews and checks, rejecting a head change mid-poll."""
    root = f"repos/{repo}"
    pr_path = f"{root}/pulls/{number}"
    pr = api(pr_path, deadline)
    head = pr["head"]["sha"]
    records: list[dict] = []
    for kind, path in (
        ("issue_comment", f"{root}/issues/{number}/comments"),
        ("review_comment", f"{pr_path}/comments"),
        ("review", f"{pr_path}/reviews"),
    ):
        for page in api(f"{path}?per_page=100", deadline, pages=True):
            records.extend({**item, "kind": kind} for item in page)
    checks = [
        check
        for page in api(
            f"{root}/commits/{head}/check-runs?per_page=100", deadline, pages=True
        )
        for check in page["check_runs"]
    ]
    if api(pr_path, deadline)["head"]["sha"] != head:
        raise RuntimeError("PR head changed during poll; retrying")
    return {"head": head, "state": pr["state"], "records": records, "checks": checks}


def status(value: str) -> str:
    """Keep completion, running, quota and failure distinct, preserving unknowns."""
    value = value.lower()
    if any(word in value for word in ("quota", "limit", "capacity")):
        return "quota"
    if value in {"completed", "success", "neutral"}:
        return "completed"
    if value in {"queued", "pending", "in_progress", "running"}:
        return "running"
    if value in {"failure", "failed", "error", "errored", "cancelled", "timed_out"}:
        return "failed"
    return value or "unknown"


def codex_states(data: dict, bot: str = BOT) -> dict:
    """Extract explicit current-head evidence, without inferring missing reviews."""
    evidence: dict[str, dict] = {}
    head = data["head"]
    for record in data["records"]:
        author = (record.get("user") or {}).get("login") or ""
        if author.lower() != bot.lower():
            continue
        url = record.get("html_url", "")
        if (
            record["kind"] == "review"
            and record.get("commit_id") == head
            and record.get("submitted_at")
            and record.get("state") in {"APPROVED", "COMMENTED", "CHANGES_REQUESTED"}
        ):
            evidence["submitted_review"] = {
                "status": "quota"
                if is_quota_notice(record.get("body") or "")
                else "completed",
                "id": record["id"],
                "url": url,
            }
        for match in SUMMARY.finditer(record.get("body") or ""):
            try:
                lanes = json.loads(match[1])
            except ValueError:
                continue
            if not isinstance(lanes, dict):
                continue
            for lane, item in lanes.items():
                if isinstance(item, dict) and item.get("commit_sha") == head:
                    evidence[f"summary:{lane}"] = {
                        "status": status(str(item.get("status", ""))),
                        "id": record["id"],
                        "url": url,
                    }
    for check in data["checks"]:
        app = check.get("app") or {}
        if app.get("slug") != APP or check.get("head_sha") != head:
            continue
        raw = check.get("conclusion") if check["status"] == "completed" else "running"
        source = f"check:{check['name']}"
        if evidence.get(source, {}).get("id", 0) > check["id"]:
            continue
        evidence[source] = {
            "status": status(raw or "unknown"),
            "id": check["id"],
            "url": check.get("html_url", ""),
        }
    return evidence or {"review": {"status": "missing"}}


def transition(previous: dict, data: dict, bot: str = BOT) -> tuple[dict, list[dict]]:
    """Build durable deduplication state and alerts for a complete snapshot."""
    seen = dict(previous.get("seen", {}))
    events = []
    baseline = not previous.get("initialized")
    head = data["head"]
    codex = codex_states(data, bot)
    if baseline:
        backlog_records = [
            r
            for r in data["records"]
            if r.get("body") and (r["kind"] != "review" or r.get("submitted_at"))
        ]
        events.append(
            {
                "event": "baseline",
                "head": head,
                "codex": codex,
                "backlog": [r.get("html_url", "") for r in backlog_records],
                "backlog_authors": {
                    r.get("html_url", ""): (r.get("user") or {}).get("login") or ""
                    for r in backlog_records
                },
            }
        )
        if data["state"] != "open":
            events.append({"event": "pr_state", "state": data["state"], "head": head})
    elif previous["head"] != head:
        events.append({"event": "head_changed", "head": head})
    for record in data["records"]:
        if record["kind"] == "review" and not record.get("submitted_at"):
            continue
        key = f"{record['kind']}:{record['id']}"
        body = record.get("body") or ""
        digest = hashlib.sha256(
            json.dumps([body, record.get("state")]).encode()
        ).hexdigest()
        if not baseline and seen.get(key) != digest:
            event = {
                "event": "comment_edited" if key in seen else "comment_added",
                "kind": record["kind"],
                "id": record["id"],
                "author": (record.get("user") or {}).get("login") or "",
                "url": record.get("html_url", ""),
                "fingerprint": digest,
            }
            if event["author"].lower() == bot.lower() and is_quota_notice(body):
                event["diagnostic"] = "quota (comment does not prove head coverage)"
            events.append(event)
        seen[key] = digest
    if not baseline:
        old_codex = previous.get("codex", {}) if previous["head"] == head else {}
        for source, item in codex.items():
            if old_codex.get(source) != item:
                events.append(
                    {"event": "codex_state", "head": head, "source": source, **item}
                )
        if previous.get("pr_state") != data["state"]:
            events.append({"event": "pr_state", "state": data["state"], "head": head})
    state = {
        "version": 1,
        "initialized": True,
        "head": head,
        "pr_state": data["state"],
        "seen": seen,
        "codex": codex,
    }
    return state, events


def save(path: Path, state: dict) -> None:
    """Replace state atomically so a partial write cannot erase deduplication."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, sort_keys=True) + "\n")
    temporary.replace(path)


def validate_state(value: Any, identity: str) -> dict:
    """Reject malformed durable state before polling or emitting transitions."""
    if not isinstance(value, dict):
        raise ValueError("state must be a JSON object")
    if value and (
        value.get("target") != identity
        or type(value.get("version")) is not int
        or value["version"] != 1
    ):
        raise ValueError("state belongs to another PR or unsupported version")
    if "error" in value and not isinstance(value["error"], str):
        raise ValueError("state error fingerprint must be a string")
    initialized = value.get("initialized", False)
    if not isinstance(initialized, bool):
        raise ValueError("state initialized flag must be boolean")
    if not initialized:
        if any(key in value for key in ("head", "pr_state", "seen", "codex")):
            raise ValueError("uninitialized state contains poll data")
        return value
    if not isinstance(value.get("head"), str) or not value["head"]:
        raise ValueError("initialized state requires a head")
    if not isinstance(value.get("pr_state"), str) or not value["pr_state"]:
        raise ValueError("initialized state requires a PR state")
    seen = value.get("seen")
    if not isinstance(seen, dict) or any(
        not isinstance(key, str) or not isinstance(digest, str)
        for key, digest in seen.items()
    ):
        raise ValueError("state seen map must contain string fingerprints")
    codex = value.get("codex")
    if not isinstance(codex, dict) or any(
        not isinstance(source, str)
        or not isinstance(item, dict)
        or not isinstance(item.get("status"), str)
        or ("id" in item and type(item["id"]) is not int)
        or ("url" in item and not isinstance(item["url"], str))
        for source, item in codex.items()
    ):
        raise ValueError("state codex map has an invalid shape")
    return value


def emit(event: dict) -> None:
    """Flush one compact alert for an external output watcher."""
    print(json.dumps(event, separators=(",", ":")), flush=True)


def notify_terminal(
    args: argparse.Namespace,
    notify: Callable[[list[dict], str], bool] | None,
    event: str,
    head: str,
) -> None:
    """Retry terminal delivery within a bounded grace period without more polling."""
    if notify is None:
        return
    for attempt in range(args.max_errors):
        try:
            notify([{"event": event}], head)
            return
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            emit(
                {
                    "event": "terminal_notification_error",
                    "terminal": event,
                    "attempt": attempt + 1,
                    "detail": str(error)[:500],
                }
            )
            if attempt + 1 == args.max_errors:
                raise
            time.sleep(min(args.interval, 1))


def watch(
    args: argparse.Namespace,
    notify: Callable[[list[dict], str], bool] | None = None,
    stop: Callable[[], bool] | None = None,
) -> int:
    """Poll with bounded backoff and persist only fully collected snapshots."""
    path = args.state
    identity = f"{args.repo}#{args.pr}"
    previous = validate_state(
        json.loads(path.read_text()) if path.exists() else {}, identity
    )
    deadline = time.monotonic() + args.timeout
    failures = 0
    last_error = None
    while time.monotonic() < deadline:
        if stop and stop():
            return 0
        try:
            data = snapshot(args.repo, args.pr, deadline)
            updated, events = transition(previous, data, args.bot_login)
            updated["target"] = identity
            for event in events:
                emit(event)
            notified = notify(events, data["head"]) if notify else False
            if not notified and stop and stop():
                return 0
            save(path, updated)
            previous = updated
            if failures:
                emit({"event": "poll_recovered"})
            failures = 0
            last_error = None
            if args.once or data["state"] != "open":
                return 0
            if args.stop_on_event and (
                notified
                if notify
                else any(e["event"] != "baseline" or e.get("backlog") for e in events)
            ):
                return 0
            delay = args.interval
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            failures += 1
            detail = str(error)[:500]
            fingerprint = hashlib.sha256(detail.encode()).hexdigest()
            if last_error != fingerprint:
                last_error = fingerprint
                previous["error"] = fingerprint
                previous["target"] = identity
                previous["version"] = 1
                emit({"event": "poll_error", "detail": detail})
                save(path, previous)
            if args.once or failures >= args.max_errors:
                notify_terminal(args, notify, "watch_failed", previous.get("head", ""))
                return 1
            delay = min(args.interval * 2 ** min(failures, 8), 300)
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
    emit({"event": "watch_timeout"})
    notify_terminal(args, notify, "watch_timeout", previous.get("head", ""))
    return 2


def main() -> int:
    """Parse the read-only watcher CLI and report invalid state without a traceback."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Example: uv run python scripts/watch_pr.py 1010 --repo "
            "davidbzyk/general-environments --stop-on-event > .review/watch.jsonl & "
            "First poll lists existing comment URLs once; restart uses saved state. "
            "No output means no change, never review completion. "
            "Exit: 0 event/once/closed, "
            "1 error, 2 timeout. Alerts are at least once across crashes; "
            "run one watcher per state file."
        ),
    )
    parser.add_argument("pr", type=int, help="pull request number")
    parser.add_argument("--repo", required=True, help="GitHub OWNER/REPO")
    parser.add_argument(
        "--bot-login", default=BOT, help="Codex bot login for review evidence"
    )
    parser.add_argument("--state", type=Path, help="durable JSON state path")
    parser.add_argument(
        "--interval", type=float, default=150, help="poll seconds (default: 150)"
    )
    parser.add_argument(
        "--timeout", type=float, default=3600, help="total seconds (default: 3600)"
    )
    parser.add_argument(
        "--max-errors", type=int, default=5, help="consecutive failures before exit"
    )
    parser.add_argument(
        "--once", action="store_true", help="poll once, useful for baseline or resume"
    )
    parser.add_argument(
        "--stop-on-event",
        action="store_true",
        help="exit after an alert beyond baseline",
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo) or args.pr <= 0:
        parser.error("provide OWNER/REPO and a positive PR number")
    if (
        not all(math.isfinite(v) and v > 0 for v in (args.interval, args.timeout))
        or args.max_errors <= 0
    ):
        parser.error("interval, timeout and max-errors must be positive")
    args.state = args.state or (
        Path.home() / ".cache" / "ge-watch-pr" / args.repo / f"{args.pr}.json"
    )
    try:
        return watch(args)
    except (OSError, ValueError) as error:
        emit({"event": "state_error", "detail": str(error)[:500]})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
