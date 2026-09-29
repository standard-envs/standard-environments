"""Streams the main VM's container logs from Cloud Logging into
logs/prod-<service>-<date>.log, beside the files the dev tasks tee to."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGS = REPO_ROOT / "logs"
LOG_NAME = "gcplogs-docker-driver"
#: Compose's service label, which infra/main-vm/compose.yaml asks gcplogs to carry.
SERVICE_LABEL = "com.docker.compose.service"
PAGE = 1000

Gcloud = Callable[[list[str]], str]


def gcloud(args: list[str]) -> str:
    return subprocess.run(
        ["gcloud", *args], check=True, capture_output=True, text=True
    ).stdout


def read_after(
    run: Gcloud, project: str, instance: str, cursor: str
) -> list[dict[str, object]]:
    """Entries received after `cursor`: receive time, since a late entry keeps its own
    earlier timestamp and a timestamp cursor would skip it."""
    query = (
        f'logName="projects/{project}/logs/{LOG_NAME}" '
        f'AND jsonPayload.instance.name="{instance}" '
        f'AND receiveTimestamp>"{cursor}"'
    )
    out = run(
        ["logging", "read", query, f"--project={project}", "--order=asc",
         f"--limit={PAGE}", "--format=json"]
    )  # fmt: skip
    entries = json.loads(out or "[]")
    return sorted(entries, key=lambda entry: str(entry.get("receiveTimestamp", "")))


def service_of(entry: dict[str, object]) -> str:
    payload = entry.get("jsonPayload") or {}
    container = payload.get("container") or {} if isinstance(payload, dict) else {}
    labels = container.get("metadata") or {}
    name = labels.get(SERVICE_LABEL) or str(container.get("name", "")).strip("/")
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name) or "vm"


def append(entries: Iterable[dict[str, object]], logs: Path) -> None:
    logs.mkdir(parents=True, exist_ok=True)
    handles: dict[Path, list[str]] = {}
    for entry in entries:
        stamp = str(entry.get("timestamp", ""))
        payload = entry.get("jsonPayload") or {}
        message = payload.get("message", "") if isinstance(payload, dict) else ""
        path = logs / f"prod-{service_of(entry)}-{stamp[:10]}.log"
        handles.setdefault(path, []).append(f"{stamp} {str(message).rstrip()}\n")
    for path, lines in handles.items():
        with path.open("a", encoding="utf-8") as handle:
            handle.writelines(lines)


def poll(
    run: Gcloud, project: str, instance: str, cursor: str, seen: set[str], logs: Path
) -> tuple[str, set[str]]:
    """One pass; `seen` holds the insert ids at the cursor, which `>` can return."""
    fresh = [
        entry
        for entry in read_after(run, project, instance, cursor)
        if entry.get("insertId") not in seen
    ]
    append(fresh, logs)
    if not fresh:
        return cursor, seen
    last = str(fresh[-1]["receiveTimestamp"])
    at_last = {str(e.get("insertId")) for e in fresh if e["receiveTimestamp"] == last}
    return last, at_last if last != cursor else seen | at_last


def prune(logs: Path, days: int, max_mb: int, today: date) -> list[Path]:
    """Drops prod logs older than `days`, then the oldest until the rest fit."""
    files = sorted(logs.glob("prod-*-????-??-??.log"), key=lambda p: (p.stem[-10:], p))
    removed = [p for p in files if p.stem[-10:] < (today - timedelta(days)).isoformat()]
    kept = [p for p in files if p not in removed]
    total = sum(p.stat().st_size for p in kept)
    while kept and total > max_mb * 2**20:
        oldest = kept.pop(0)
        total -= oldest.stat().st_size
        removed.append(oldest)
    for path in removed:
        path.unlink()
    return removed


def _since(value: str, now: datetime) -> str:
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
    delta = timedelta(**{units[value[-1]]: int(value[:-1])})
    return (now - delta).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", nargs="?")
    parser.add_argument("instance", nargs="?")
    parser.add_argument(
        "--since", default="10m", help="start this far back (30s/10m/2h/1d)"
    )
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--max-mb", type=int, default=2048)
    args = parser.parse_args(argv)
    if args.prune:
        for path in prune(LOGS, args.days, args.max_mb, datetime.now(UTC).date()):
            print(f"removed {path.relative_to(REPO_ROOT)}")
        return 0
    if not args.project or not args.instance:
        parser.error("project and instance are required unless --prune")
    cursor, seen = _since(args.since, datetime.now(UTC)), set[str]()
    print(
        f"streaming {args.instance} into {LOGS}/prod-<service>-<date>.log",
        file=sys.stderr,
    )
    while True:
        cursor, seen = poll(gcloud, args.project, args.instance, cursor, seen, LOGS)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
