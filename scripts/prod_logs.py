"""Streams the main VM's container logs from Cloud Logging into
logs/prod-<service>-<date>.log, beside the files the dev tasks tee to."""

from __future__ import annotations

import argparse
import codecs
import fcntl
import json
import math
import os
import random
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from io import BufferedReader
from pathlib import Path
from typing import cast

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
#: Step through the backlog without a page limit on each history window.
STEP = timedelta(minutes=5)
# Multi-page reads use the default in scripts/trace_studio_spike/cloud_experiment.py.
READ_TIMEOUT_SECONDS = 240
#: The Logging retention; an explicit event-time floor keeps gcloud's default
#: one-day --freshness from applying to a receive-time filter.
RETENTION = timedelta(days=30)

Gcloud = Callable[[list[str]], str]


def gcloud(args: list[str]) -> str:
    """Run one history read with a deadline, including pagination."""
    return subprocess.run(
        ["gcloud", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=READ_TIMEOUT_SECONDS,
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


def _filter(project: str, instance: str, zone: str | None) -> str:
    """Use the same VM and optional zone in history and tail requests."""
    return (
        f'logName="projects/{project}/logs/{LOG_NAME}" '
        f'AND jsonPayload.instance.name="{instance}"'
        + (f' AND resource.labels.zone="{zone}"' if zone else "")
    )


def read_window(
    run: Gcloud,
    project: str,
    instance: str,
    cursor: Cursor,
    until: int,
    zone: str | None = None,
) -> list[dict[str, object]]:
    """Read by receive time through `until`, overlapping history for late arrivals
    without crossing the initial lookback floor."""
    after = max(
        cursor.at - _nanos(OVERLAP),
        cursor.start if cursor.start is not None else cursor.at,
    )
    query = (
        f"{_filter(project, instance, zone)} "
        f'AND timestamp>="{rfc3339(after - _nanos(RETENTION))}" '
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
    """Select the dated file used by append and its rollback journal."""
    name = f"prod-{service_of(entry)}-{str(entry.get('timestamp', ''))[:10]}.log"
    return _target(logs, name)


def _target(logs: Path, name: str) -> Path:
    """Restrict both writes and rollback to dated log files in this directory."""
    path = logs / name
    if path.name != name or not path.match(LOG_PATTERN):
        raise ValueError(f"invalid pending log {name!r}")
    return path


def _open_file(path: str, flags: int) -> int:
    """Open a private regular file without following links or blocking on a FIFO."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    return fd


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
        with open(path, "a", encoding="utf-8", opener=_open_file) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.writelines(lines)


def _read(path: Path) -> dict:
    """Read a cursor, journal or migration marker through a no-follow descriptor."""
    with open(path, encoding="utf-8", opener=_open_file) as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def _save(path: Path, data: dict) -> None:
    """Atomically publish a private JSON file in the output directory."""
    temporary = path.with_name(f".{path.name}.tmp")
    with open(temporary, "w", encoding="utf-8", opener=_open_file) as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(data, handle)
    os.replace(temporary, path)


@dataclass
class Cursor:
    """History position and IDs already written in the overlap or live session."""

    at: int
    seen: dict[str, int] = field(default_factory=dict)
    start: int | None = None

    def __post_init__(self) -> None:
        """Keep the initial lookback floor across later overlap reads."""
        if self.start is None:
            self.start = self.at

    @classmethod
    def parse(cls, data: dict) -> Cursor:
        """Validate read state before resuming or promoting a committed journal."""
        at, seen = data["at"], data["seen"]
        start = data.get("start", at)
        if (
            type(at) is not int
            or type(start) is not int
            or start > at
            or not isinstance(seen, dict)
            or any(type(t) is not int for t in seen.values())
        ):
            raise ValueError("invalid cursor")
        return cls(at, seen, start)

    @classmethod
    def load(cls, path: Path, floor: int) -> Cursor:
        """Resume this stream after recovering any interrupted output operations."""
        with output_lock(path.parent):
            try:
                data = _read(path)
                if "pending" in data:
                    raise SystemExit(
                        f"prod_logs: {path} contains legacy pending offsets after "
                        "migration. Back up the logs and reconcile interrupted writes."
                    )
                return cls.parse(data)
            except FileNotFoundError:
                return cls(floor)
            except (OSError, ValueError, KeyError) as exc:
                raise SystemExit(
                    f"prod_logs: {path} is unreadable ({exc}); delete it to start again"
                ) from None

    def save(self, path: Path) -> None:
        """Write read state alone, including when it replaces rollback offsets."""
        path.parent.mkdir(parents=True, exist_ok=True)
        _save(path, {"at": self.at, "seen": self.seen, "start": self.start})


def _offset(path: Path) -> int:
    """Reject unsafe existing targets before recording any offsets."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"{path} is not a regular file")
    return info.st_size


def _rollback(logs: Path, offsets: object) -> None:
    """Validate the whole rollback before truncating any dated file."""
    if not isinstance(offsets, dict) or not offsets:
        raise ValueError("invalid pending offsets")
    changed = {}
    for name, size in offsets.items():
        path = _target(logs, name)
        if type(size) is not int or size < 0:
            raise ValueError(f"invalid offset for {name!r}")
        length = _offset(path)
        if length < size:
            raise ValueError(f"{name} is shorter than its rollback offset")
        if length > size:
            changed[path] = size
    for path, size in changed.items():
        with open(path, "a", opener=_open_file) as handle:
            os.ftruncate(handle.fileno(), size)


def _migrate(logs: Path) -> None:
    """Consume pre-upgrade embedded offsets once before allowing new output."""
    marker = logs / ".prod-logs-migrated"
    try:
        if _read(marker) != {"version": 1}:
            raise SystemExit(f"prod_logs: invalid migration marker {marker}")
        return
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise SystemExit(f"prod_logs: cannot read {marker} ({exc})") from None
    for path in logs.iterdir():
        # Retired hyphenated keys never describe the current shared files.
        if not path.match(".prod-logs-*.*.json"):
            continue
        try:
            data = _read(path)
        except OSError as exc:
            raise SystemExit(f"prod_logs: cannot read {path} ({exc})") from None
        except ValueError:
            continue  # The owner reports malformed cursor data on load.
        if "pending" in data:
            try:
                cursor = Cursor.parse(data)
                _rollback(logs, data["pending"])
                cursor.save(path)
            except (OSError, ValueError, KeyError) as exc:
                raise SystemExit(f"prod_logs: {path} is unreadable ({exc})") from None
    _save(marker, {"version": 1})


def recover_pending(logs: Path) -> None:
    """Roll back uncommitted writes or finish promoting a committed cursor."""
    for journal in logs.iterdir():
        if not journal.match(".prod-logs-*.*.json.pending"):
            continue
        try:
            data = _read(journal)
            if data.keys() == {"pending"}:
                _rollback(logs, data["pending"])
                journal.unlink()
            elif data.keys() == {"at", "seen", "start"}:
                Cursor.parse(data)
                os.replace(journal, journal.with_suffix(""))
            else:
                raise ValueError("invalid journal")
        except (OSError, ValueError, KeyError) as exc:
            raise SystemExit(f"prod_logs: cannot recover {journal} ({exc})") from None


@contextmanager
def output_lock(logs: Path) -> Iterator[None]:
    """Recover under the lock before any stream loads, writes or prunes."""
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / ".prod-logs.lock", "a", opener=_open_file) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _migrate(logs)
        recover_pending(logs)
        yield


@contextmanager
def exclusive(state: Path) -> Iterator[None]:
    """One stream per state file: a second would re-append what the first writes."""
    state.parent.mkdir(parents=True, exist_ok=True)
    with open(state.with_name(f"{state.name}.lock"), "a", opener=_open_file) as handle:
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


def _write(
    entries: Iterable[dict[str, object]],
    cursor: Cursor,
    logs: Path,
    state: Path | None,
    position: int | None = None,
) -> list[int]:
    """Commit under the output lock and return receive times of new live entries."""
    seen = cursor.seen.copy()
    fresh = []
    live_times = []
    for entry in entries:
        # Review, PR 4185: LogEntry.insert_id is optional on write. Cloud Logging
        # assigns it when omitted. List and tail both return those LogEntry records.
        key = str(entry["insertId"])
        received = ns(str(entry["receiveTimestamp"]))
        if key not in seen and (cursor.start is None or received > cursor.start):
            fresh.append(entry)
            seen[key] = received
            if position is None:
                live_times.append(received)
    if position is None and not fresh:
        return []
    with output_lock(logs), deferred_stop():
        journal = None
        if state is not None and fresh:
            targets = {log_path(entry, logs) for entry in fresh}
            offsets = {p.name: _offset(p) for p in targets}
            if not os.path.lexists(state):
                cursor.save(state)
            journal = state.with_suffix(".json.pending")
            _save(journal, {"pending": offsets})
        append(fresh, logs)
        if position is not None and position > cursor.at:
            cursor.at = position
            horizon = position - _nanos(OVERLAP)
            seen = {k: v for k, v in seen.items() if v > horizon}
        cursor.seen = seen
        if state is not None:
            # Replacing the offsets commits the append. Recovery can finish the rename.
            cursor.save(journal or state)
            if journal is not None:
                os.replace(journal, state)
    return live_times


def poll(
    run: Gcloud,
    project: str,
    instance: str,
    cursor: Cursor,
    now: int,
    logs: Path,
    state: Path | None = None,
    zone: str | None = None,
    *,
    live: bool = False,
) -> bool:
    """Read one history window, retaining the lag even when replay reaches now."""
    safe = now - _nanos(LAG)
    until = now if live else safe
    if until <= cursor.at:
        return True
    end = min(until, cursor.at + _nanos(STEP)) if cursor.at < safe else until
    entries = read_window(run, project, instance, cursor, end, zone)
    _write(entries, cursor, logs, state, max(cursor.at, min(safe, end)))
    return end == until


def _chunks(process: subprocess.Popen[bytes]) -> Iterator[tuple[bool, str]]:
    """Wait for either pipe and decode UTF-8 independently across chunk boundaries."""
    with selectors.DefaultSelector() as selector:
        assert process.stdout is not None and process.stderr is not None
        selector.register(process.stdout, selectors.EVENT_READ, False)
        selector.register(process.stderr, selectors.EVENT_READ, True)
        decoders = [codecs.getincrementaldecoder("utf-8")() for _ in range(2)]
        while selector.get_map():
            for key, _ in selector.select():
                pipe = cast(BufferedReader, key.fileobj)
                data = pipe.read1()
                if not data:
                    selector.unregister(pipe)
                text = decoders[key.data].decode(data, final=not data)
                if text:
                    yield key.data, text


def _tail_batches(
    process: subprocess.Popen[bytes],
) -> Iterator[list[dict[str, object]]]:
    """Emit complete array elements immediately, even before the next delimiter."""
    decoder = json.JSONDecoder()
    buffer = diagnostic = ""
    for error, text in _chunks(process):
        if error:
            sys.stderr.write(text)
            diagnostic += text
            # Cloud SDK 596.0.0 api_lib/logging/tailing.py:109–110 reports gaps
            # with this error callback and omits suppression_info from stdout.
            if re.search(r"Suppressed [0-9]+ entries due to [^\n]+\.", diagnostic):
                return
            diagnostic = diagnostic.rsplit("\n", 1)[-1]
            continue
        buffer += text
        batch = []
        # lstrip consumes the closing bracket and newline. The final assignment
        # leaves an empty buffer at EOF for a complete array.
        while buffer := buffer.lstrip(" \t\r\n[,]"):
            try:
                entry, end = decoder.raw_decode(buffer)
            except json.JSONDecodeError:
                break
            # The SDK prints GAPIC fields in snake case, history uses JSON names.
            for source, target in (
                ("insert_id", "insertId"),
                ("receive_timestamp", "receiveTimestamp"),
                ("json_payload", "jsonPayload"),
            ):
                if source in entry:
                    entry[target] = entry.pop(source)
            batch.append(entry)
            buffer = buffer[end:]
        if batch:
            yield batch
    if buffer:
        raise json.JSONDecodeError("incomplete tail entry", buffer, 0)
    status = process.wait()
    if status:
        raise subprocess.CalledProcessError(status, process.args)


def _terminate(signum: int, _frame: object) -> None:
    """Unwind the tail context so a SIGTERM to the parent also reaps gcloud."""
    raise SystemExit(128 + signum)


def tail(
    project: str, instance: str, zone: str | None
) -> Generator[list[dict[str, object]]]:
    """Run a single tail session, reaping the child even on a gap or interrupt."""
    args = [
        "gcloud",
        "alpha",
        "logging",
        "tail",
        _filter(project, instance, zone),
        f"--project={project}",
        "--format=json",
    ]
    with subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    ) as process:
        previous = signal.signal(signal.SIGTERM, _terminate)
        try:
            yield from _tail_batches(process)
        finally:
            signal.signal(signal.SIGTERM, previous)
            if process.returncode is None:
                process.kill()
                process.wait()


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
    """Replay history around each subscription, backing off on failure."""
    while True:
        try:
            snapshot = clock()
            while not poll(
                run,
                project,
                instance,
                cursor,
                snapshot,
                logs,
                state,
                zone,
                live=passes is None,
            ):
                pass
            if passes is not None:
                return cursor
            with closing(tail(project, instance, zone)) as batches:
                bounds: tuple[int, int] | None = None
                for index, entries in enumerate(batches):
                    times = _write(entries, cursor, logs, state)
                    if index == 0:
                        # Even a duplicate confirms delivery. Cover the handoff without
                        # moving the replay floor past a delayed suppression warning.
                        gap = read_window(run, project, instance, cursor, clock(), zone)
                        _write(gap, cursor, logs, state)
                    if not times:
                        continue
                    if bounds is not None:
                        times.extend(bounds)
                    bounds = min(times), max(times)
                    if bounds[1] - bounds[0] >= _nanos(STEP):
                        break
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ) as exc:
            detail = str(exc)
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
                detail = exc.stderr
            if passes is not None:
                raise SystemExit(f"prod_logs: read failed: {detail.strip()}") from None
            print(
                f"prod_logs: read failed, retrying: {detail.strip()}", file=sys.stderr
            )
            sleep(random.uniform(interval / 2, interval))


def prune(logs: Path, days: int, max_mb: int, today: date) -> list[Path]:
    """Drops prod logs older than `days`, then the oldest until the rest fit."""
    with output_lock(logs):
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
        # Review, shown invalid: read_window never reads below the first-run floor
        # (cursor.start), so this bound is the earliest one written. A fixed year is a
        # chosen number (Code rule 12); the round trip is the limit, and a host that
        # pads %Y accepts earlier years.
        datetime.fromisoformat(rfc3339(time.time_ns() - _nanos(delta + RETENTION)))
    except (KeyError, IndexError, ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"{value!r}: use 30s, 10m, 2h or 1d") from None
    return delta


def _interval(value: str) -> float:
    """Require a positive, finite retry delay in seconds."""
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("use a finite number greater than zero")
    return seconds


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
    parser.add_argument(
        "--interval",
        type=_interval,
        default=5.0,
        help="retry after 50–100%% of this finite positive delay (seconds, default 5)",
    )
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
