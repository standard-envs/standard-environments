"""Streams the main VM's container logs from Cloud Logging into
logs/prod-<service>-<date>.log, beside the files the dev tasks tee to."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGS = REPO_ROOT / "logs"
LOG_PATTERN = "prod-*-????-??-??.log"
LOG_NAME = "gcplogs-docker-driver"
#: Compose's service label, which infra/main-vm/compose.yaml asks gcplogs to carry.
SERVICE_LABEL = "com.docker.compose.service"
#: A window closes this far behind now, and each read re-reads this much before its
#: cursor, deduplicated by insert id, for entries that become readable late.
LAG = timedelta(seconds=10)
OVERLAP = timedelta(minutes=2)
#: The most one read covers; reads carry no page limit, so each window is complete.
STEP = timedelta(minutes=5)
#: The Logging retention; an explicit event-time floor keeps gcloud's default
#: one-day --freshness from applying to a receive-time filter.
RETENTION = timedelta(days=30)

Gcloud = Callable[[list[str]], str]


def gcloud(args: list[str]) -> str:
    return subprocess.run(
        ["gcloud", *args], check=True, capture_output=True, text=True
    ).stdout


def _nanos(delta: timedelta) -> int:
    return int(delta.total_seconds() * 10**9)


def ns(stamp: str) -> int:
    """RFC 3339 to epoch nanoseconds; Cloud Logging trims trailing fraction zeros."""
    whole, _, fraction = stamp.rstrip("Z").partition(".")
    seconds = datetime.fromisoformat(whole).replace(tzinfo=UTC).timestamp()
    return int(seconds) * 10**9 + int(fraction.ljust(9, "0")[:9] or 0)


def rfc3339(nanos: int) -> str:
    seconds, fraction = divmod(nanos, 10**9)
    whole = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{whole}.{fraction:09d}Z"


def read_window(
    run: Gcloud,
    project: str,
    instance: str,
    after: int,
    until: int,
    zone: str | None = None,
) -> list[dict[str, object]]:
    """Every entry received in (after, until]: receive time, since a late entry keeps
    its own earlier timestamp and a timestamp cursor would skip it."""
    query = (
        f'logName="projects/{project}/logs/{LOG_NAME}" '
        f'AND jsonPayload.instance.name="{instance}" '
        + (f'AND resource.labels.zone="{zone}" ' if zone else "")
        + f'AND timestamp>="{rfc3339(after - _nanos(RETENTION))}" '
        f'AND receiveTimestamp>"{rfc3339(after)}" '
        f'AND receiveTimestamp<="{rfc3339(until)}"'
    )
    out = run(
        ["logging", "read", query, f"--project={project}", "--order=asc",
         "--format=json"]
    )  # fmt: skip
    entries = json.loads(out or "[]")
    return sorted(entries, key=lambda entry: ns(str(entry["receiveTimestamp"])))


def service_of(entry: dict[str, object]) -> str:
    payload = entry.get("jsonPayload") or {}
    container = payload.get("container") or {} if isinstance(payload, dict) else {}
    labels = container.get("metadata") or {}
    name = labels.get(SERVICE_LABEL) or str(container.get("name", "")).strip("/")
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name) or "vm"


def log_path(entry: dict[str, object], logs: Path) -> Path:
    return logs / f"prod-{service_of(entry)}-{str(entry.get('timestamp', ''))[:10]}.log"


def append(entries: Iterable[dict[str, object]], logs: Path) -> None:
    """Create the logs folder and append each entry to its dated log."""
    logs.mkdir(parents=True, exist_ok=True)
    handles: dict[Path, list[str]] = {}
    for entry in entries:
        stamp = str(entry.get("timestamp", ""))
        payload = entry.get("jsonPayload") or {}
        message = payload.get("message", "") if isinstance(payload, dict) else ""
        handles.setdefault(log_path(entry, logs), []).append(
            f"{stamp} {str(message).rstrip()}\n"
        )
    for path, lines in handles.items():
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600),
            "a",
            encoding="utf-8",
        ) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.writelines(lines)


@dataclass
class Cursor:
    """Where the stream stands, kept beside the logs so a restart resumes there."""

    at: int
    #: Insert ids already written inside the overlap, with their receive times.
    seen: dict[str, int] = field(default_factory=dict)
    #: Where the first run began; the overlap never reads before it.
    start: int | None = None
    #: Log sizes before a batch's append, kept until its cursor is saved; a load
    #: that finds them truncates back, so a killed append is re-read, never doubled.
    pending: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.start is None:
            self.start = self.at

    @classmethod
    def load(cls, path: Path, floor: int) -> Cursor:
        """Resume under the output lock, using the floor for a new stream."""
        with output_lock(path.parent):
            return cls.recover(path, floor)

    @classmethod
    def recover(cls, path: Path, floor: int) -> Cursor:
        """Roll back any unfinished batch while the caller holds the output lock."""
        if not path.exists():
            return cls(floor)
        try:
            state = json.loads(path.read_text())
            seen = {k: int(v) for k, v in state["seen"].items()}
            cursor = cls(int(state["at"]), seen, int(state.get("start", state["at"])))
            pending = {k: int(v) for k, v in state.get("pending", {}).items()}
            for name, size in pending.items():
                log = path.parent / name
                if (
                    log.name != name
                    or not log.match(LOG_PATTERN)
                    or log.is_symlink()
                    or size < 0
                ):
                    raise ValueError(f"invalid pending log {name!r}")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SystemExit(
                f"prod_logs: {path} is unreadable ({exc}); delete it to start again"
            ) from None
        for name, size in pending.items():
            log = path.parent / name
            if log.exists() and log.stat().st_size > size:
                os.truncate(log, size)
        if pending:
            cursor.save(path)
        return cursor

    def save(self, path: Path) -> None:
        """Write the cursor atomically, replacing any earlier state file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        state = {"at": self.at, "seen": self.seen, "start": self.start}
        if self.pending:
            state["pending"] = self.pending
        with os.fdopen(
            os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(json.dumps(state))
        os.replace(temporary, path)


@contextmanager
def output_lock(logs: Path) -> Iterator[None]:
    """Serialize changes to the dated files shared by different streams."""
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / ".prod-logs.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def recover_pending(logs: Path) -> None:
    """Under the output lock, undo interrupted appends before files change again."""
    for state in logs.iterdir():
        # Retired keys have a dash between project and instance instead of a dot.
        if state.match(".prod-logs-*.*.json"):
            Cursor.recover(state, floor=0)


@contextmanager
def exclusive(state: Path) -> Iterator[None]:
    """One stream per state file: a second would re-append what the first writes."""
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.with_name(f"{state.name}.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"prod_logs: another stream holds {state.name}") from None
        yield


@contextmanager
def deferred_stop() -> Iterator[None]:
    """SIGINT and SIGTERM wait for the block, so lines and cursor land together."""
    pending: list[int] = []
    stops = (signal.SIGINT, signal.SIGTERM)
    previous = {
        sig: signal.signal(sig, lambda got, _: pending.append(got)) for sig in stops
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        for got in pending:
            signal.raise_signal(got)


def poll(
    run: Gcloud,
    project: str,
    instance: str,
    cursor: Cursor,
    now: int,
    logs: Path,
    state: Path | None = None,
    zone: str | None = None,
) -> bool:
    """Writes the overlap plus at most `STEP` past the cursor in one read, and reports
    whether that reached now."""
    until = now - _nanos(LAG)
    if until <= cursor.at:
        return True
    end = min(until, cursor.at + _nanos(STEP))
    after = max(cursor.at - _nanos(OVERLAP), cursor.start or cursor.at)
    entries = read_window(run, project, instance, after, end, zone)
    fresh = [e for e in entries if str(e.get("insertId")) not in cursor.seen]
    with output_lock(logs), deferred_stop():
        if fresh:
            recover_pending(logs)
        if state is not None and fresh:
            targets = {log_path(entry, logs) for entry in fresh}
            cursor.pending = {
                p.name: p.stat().st_size if p.exists() else 0 for p in targets
            }
            cursor.save(state)
            cursor.pending = {}
        append(fresh, logs)
        for entry in fresh:
            cursor.seen[str(entry.get("insertId"))] = ns(str(entry["receiveTimestamp"]))
        cursor.at = end
        horizon = end - _nanos(OVERLAP)
        cursor.seen = {k: v for k, v in cursor.seen.items() if v > horizon}
        if state is not None:
            cursor.save(state)
    return end == until


def stream(
    run: Gcloud,
    project: str,
    instance: str,
    cursor: Cursor,
    logs: Path,
    *,
    zone: str | None = None,
    state: Path | None = None,
    interval: float,
    passes: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], int] = time.time_ns,
) -> Cursor:
    """Polls until `passes` caught-up passes run out, draining a backlog without
    sleeping; an endless stream retries a failed read, a bounded one exits on it."""
    while passes is None or passes > 0:
        try:
            caught_up = poll(run, project, instance, cursor, clock(), logs, state, zone)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            if passes is not None:
                raise SystemExit(f"prod_logs: read failed: {detail.strip()}") from None
            print(
                f"prod_logs: read failed, retrying: {detail.strip()}", file=sys.stderr
            )
            sleep(interval)
            continue
        if not caught_up:
            continue
        passes = None if passes is None else passes - 1
        if passes != 0:
            sleep(interval)
    return cursor


def prune(logs: Path, days: int, max_mb: int, today: date) -> list[Path]:
    """Drops prod logs older than `days`, then the oldest until the rest fit."""
    with output_lock(logs):
        recover_pending(logs)
        return _prune_locked(logs, days, max_mb, today)


def _prune_locked(logs: Path, days: int, max_mb: int, today: date) -> list[Path]:
    """Keep the file set and sizes stable from selection through deletion."""
    regular = (p for p in logs.glob(LOG_PATTERN) if p.is_file() and not p.is_symlink())
    files = sorted(regular, key=lambda p: (p.stem[-10:], p))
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


def _since(value: str) -> timedelta:
    """A lookback of 0 or more whose first-run bound datetime can format and parse."""
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
    try:
        delta = timedelta(**{units[value[-1]]: int(value[:-1])})
        if delta < timedelta(0):
            raise ValueError(value)
        # Review, shown invalid: poll's `after` never falls below the first-run floor
        # (cursor.start), so this bound is the earliest one written. A fixed year is a
        # chosen number (Code rule 12); the round trip is the limit, and a host that
        # pads %Y accepts earlier years.
        datetime.fromisoformat(rfc3339(time.time_ns() - _nanos(delta + RETENTION)))
    except (KeyError, IndexError, ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"{value!r}: use 30s, 10m, 2h or 1d") from None
    return delta


def _non_negative(value: str) -> int:
    """A `--days` or `--max-mb` value: a whole number, 0 or more."""
    try:
        if (number := int(value)) >= 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"{value!r}: use a whole number of 0 or more")


def _days(value: str) -> int:
    """A `--days` value: `_non_negative`, and a cutoff that `date` can represent."""
    days = _non_negative(value)
    try:
        datetime.now(UTC).date() - timedelta(days)
    except OverflowError:
        raise argparse.ArgumentTypeError(
            f"{value!r}: no date that many days ago"
        ) from None
    return days


def main(argv: list[str] | None = None) -> int:
    """Prune old logs with `--prune`, else stream one instance's logs into LOGS."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", nargs="?")
    parser.add_argument("instance", nargs="?")
    parser.add_argument("--zone", help="the VM's zone, which the query also filters on")
    parser.add_argument(
        "--since",
        type=_since,
        default="10m",
        help="a first run starts this far back (30s/10m/2h/1d)",
    )
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--days", type=_days, default=14)
    parser.add_argument("--max-mb", type=_non_negative, default=2048)
    args = parser.parse_args(argv)
    if args.prune:
        for path in prune(LOGS, args.days, args.max_mb, datetime.now(UTC).date()):
            print(f"removed {path.relative_to(REPO_ROOT)}")
        return 0
    if not args.project or not args.instance:
        parser.error("project and instance are required unless --prune")
    where = f"{args.project}.{args.instance}"
    if args.zone:
        where += f"@{args.zone}"
    state = LOGS / f".prod-logs-{where}.json"
    with exclusive(state):
        cursor = Cursor.load(state, time.time_ns() - _nanos(args.since))
        print(
            f"streaming {args.instance} into {LOGS}/prod-<service>-<date>.log",
            file=sys.stderr,
        )
        stream(
            gcloud,
            args.project,
            args.instance,
            cursor,
            LOGS,
            zone=args.zone,
            state=state,
            interval=args.interval,
            passes=1 if args.once else None,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
