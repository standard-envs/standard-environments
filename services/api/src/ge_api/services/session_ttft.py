"""First-token delays from the session files a CLI saves with its run (ADR-0035)."""

from __future__ import annotations

import io
import json
import re
import sqlite3
import struct
from array import array
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain, starmap
from typing import Any, NamedTuple

from ge_api.services.agent_files import read_agent_files
from ge_api.services.gateway_ttft import (
    # Review note: private, as only the two first-token readers use it.
    TTFT_PERCENTILES,
    _instant,
)
from ge_api.services.trace_outline import mapping
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, agent_files
from ge_cli_core.claude_code_projection import SYNTHETIC_MODEL
from ge_cli_core.codex_session import own_events

# Review note: private, as only Antigravity's own readers walk its wire format.
from ge_core.agy_checkpoint import _varint
from ge_core.harbor.trajectory_metrics import metric_number
from ge_core.storage_stream import ReadBudget

#: One model call: the model it names, and its first-token delay in ms when recorded.
Call = tuple[str | None, float | None]


def _rows(data: bytes, *kinds: str) -> Iterator[dict[str, Any]]:
    """The JSONL rows that mention one of *kinds*, up to the first line cut short."""
    wanted = re.compile(b'"(?:' + "|".join(kinds).encode() + b')"')
    for line in io.BytesIO(data):
        if wanted.search(line):
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                return
            if isinstance(row, dict):
                yield row


def _ms(value: Any) -> float | None:
    """An ISO timestamp in epoch milliseconds."""
    moment: datetime | None = _instant(value)
    return None if moment is None else moment.timestamp() * 1000


def _delay(start: float | None, first: Any) -> float | None:
    """Milliseconds from *start* to *first*; None when either is missing or it is
    negative, which `gateway_ttft` leaves out too."""
    at = metric_number(first)
    if start is None or at is None:
        return None
    return metric_number(round(at - start, 3))


def _codex(data: bytes) -> Iterator[Call]:
    """From the last input row to the start of the call's first output item; the
    call's usage row, or the end of the file, closes it."""
    model = sent = None
    call: Call | None = None
    first = next(_rows(data[: data.find(b"\n") + 1], "session_meta"), {})
    is_own = own_events(first)
    for row in _rows(
        data,
        "turn_context",
        "response_item",
        "item_completed",
        "token_count",
        "token_usage_record",
    ):
        if is_own is not None and not is_own(row):
            continue
        payload, kind = mapping(row.get("payload")), row.get("type")
        part = str(payload.get("type"))
        if kind == "turn_context":
            model = payload.get("model")
        elif part == "token_count" or kind == "token_usage_record":
            if call is not None:
                yield call
            call = None
        elif kind == "response_item" and (
            part.endswith("_output")
            or (part == "message" and payload.get("role") != "assistant")
        ):
            sent = _ms(row.get("timestamp"))
        elif call is None and part == "item_completed":
            if mapping(payload.get("item")).get("type") in (
                "Reasoning",
                "AgentMessage",
            ):
                call = model, _delay(sent, payload.get("started_at_ms"))
        elif call is None and part in (
            "reasoning",
            "message",
            "custom_tool_call",
            "function_call",
        ):
            # Review finding (use the row's `timestamp` when it has no `create_time`)
            # does not hold: the row is written when the item ends, 15 s after its start
            # in one committed 0.162.1 session. 0.147.0 saved no start; no board has it,
            # and all 3,099 calls sampled from boards had one (2026-12-23).
            made = metric_number(
                mapping(payload.get("internal_chat_message_metadata_passthrough")).get(
                    "create_time"
                )
            )
            call = model, _delay(sent, None if made is None else made * 1000)
    if call is not None:
        yield call


def _claude(data: bytes) -> Iterator[Call]:
    """From the request, else the last input, to the start of the thinking a call
    opens with; a call that opens with anything else records no first token."""
    sent = requested = None
    seen = set()
    copied = False
    for row in _rows(
        data, "fork-context-ref", "user", "attachment", "api-request", "assistant"
    ):
        kind, message = row.get("type"), mapping(row.get("message"))
        if kind == "fork-context-ref":
            # The parent's call that started this fork comes next, then its own task.
            copied, sent, requested = True, None, None
        elif copied and kind != "user":
            continue
        elif kind in ("user", "attachment"):
            copied = False
            sent = _ms(row.get("timestamp")) or sent
        elif kind == "api-request":
            requested = _ms(row.get("timestamp"))
        elif kind == "assistant" and (name := str(message.get("id"))) not in seen:
            seen.add(name)
            ended = _ms(row.get("timestamp"))
            thought = metric_number(row.get("thinkingDurationMs"))
            # Only a row that holds thinking carries its duration.
            began = ended - thought if ended and thought is not None else None
            start = sent if requested is None else requested
            if message.get("model") != SYNTHETIC_MODEL:
                yield message.get("model"), _delay(start, began)
            requested = None


def _grok(data: bytes) -> Iterator[Call]:
    """From each loop's start to its `first_token` event."""
    model = started = None
    for row in _rows(data, "turn_started", "loop_started", "first_token"):
        kind = row.get("type")
        if kind == "turn_started":
            model = row.get("model_id")
        elif kind == "loop_started":
            if started is not None:
                yield model, None
            started = _ms(row.get("ts"))
        elif kind == "first_token" and started is not None:
            yield model, _delay(started, _ms(row.get("ts")))
            started = None
    if started is not None:
        yield model, None


def _fields(data: bytes) -> dict[int, Any]:
    """One protobuf message's varint and byte fields by number, the last one winning."""
    found: dict[int, Any] = {}
    offset = 0
    while offset < len(data):
        tag, offset = _varint(data, offset)
        wire = tag & 7
        if wire in (0, 2):
            number, offset = _varint(data, offset)
            found[tag >> 3] = number
            if wire == 2:
                found[tag >> 3] = data[offset : offset + number]
                offset += number
        elif wire in (1, 5):
            offset += 8 if wire == 1 else 4
        else:
            raise ValueError("Unsupported protobuf wire type")
    if offset > len(data):
        raise ValueError("Truncated protobuf field")
    return found


def _checksum(data: bytes, order: str, seed: tuple[int, int]) -> tuple[int, int]:
    """SQLite's running checksum of *data*, whose words are in *order*."""
    a, b = seed
    for x, y in struct.iter_unpack(order + "II", data):
        a = (a + x + b) & 0xFFFFFFFF
        b = (b + y + a) & 0xFFFFFFFF
    return a, b


def _with_log(data: bytes, log: bytes) -> bytes:
    """A SQLite file with the committed pages of its write-ahead *log* put in, as
    SQLite does on opening it (sqlite.org/fileformat2.html#walformat)."""
    if len(log) < 32:
        return data
    magic, _, size, _, *salts, sum1, sum2 = struct.unpack(">8I", log[:32])
    order = ">" if magic & 1 else "<"
    seed = _checksum(log[:24], order, (0, 0))
    if magic >> 1 != 0x377F0682 >> 1 or seed != (sum1, sum2):
        return data
    if not 512 <= size <= 65_536 or size & (size - 1):
        raise ValueError("Unsupported write-ahead log page size")
    # Each page's newest committed bytes; SQLite reads the file for any other page,
    # and the last commit says how many pages there are.
    newest, waiting, held = dict[int, bytes](), dict[int, bytes](), 0
    for at in range(32, len(log) - size - 23, size + 24):
        number, pages, *own, sum1, sum2 = struct.unpack_from(">6I", log, at)
        page = log[at + 24 : at + 24 + size]
        seed = _checksum(log[at : at + 8] + page, order, seed)
        # The first frame left from an earlier log, or cut short, ends this one.
        if own != salts or seed != (sum1, sum2):
            break
        waiting[number] = page
        if pages:
            newest.update(waiting)
            waiting, held = {}, pages
    if not held:
        return data
    if held * size > len(data) + len(log):
        raise ValueError("Write-ahead log names pages it does not hold")
    whole = bytearray(data[: held * size].ljust(held * size, b"\0"))
    for number, page in newest.items():
        if 0 < number <= held:
            whole[(number - 1) * size : number * size] = page
    return bytes(whole)


def _antigravity(data: bytes, log: bytes) -> Iterator[Call]:
    """The time to first token Antigravity records for each call (field 1.11)."""
    whole = _with_log(data, log)
    with closing(sqlite3.connect(":memory:")) as database:
        # A copy in memory has no log, so its header must not ask for one.
        database.deserialize(whole[:18] + b"\1\1" + whole[20:])
        database.execute("PRAGMA trusted_schema=OFF")
        database.execute("PRAGMA ignore_check_constraints=ON")
        # The run could write this file, and a view, a trigger or a generated column
        # could run any query or expression of its own.
        if database.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view') UNION ALL "
            "SELECT 1 FROM sqlite_master AS made, pragma_table_xinfo(made.name) "
            "WHERE hidden IN (2, 3) LIMIT 1"
        ).fetchone():
            raise ValueError("Unsupported Antigravity conversation schema")
        # Pages that share a child would be read again for each of its parents.
        if database.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("Damaged Antigravity conversation database")
        for (blob,) in database.execute("SELECT data FROM gen_metadata"):
            timing = _fields(_fields(blob or b"").get(1, b"")).get(11)
            if timing is None:
                yield None, None
                continue
            waited = _fields(timing)
            yield None, _delay(0, waited.get(1, 0) * 1e3 + waited.get(2, 0) / 1e6)


class SessionReader(NamedTuple):
    """One CLI's session files under a step's `agent/`, and what reads their calls."""

    pattern: re.Pattern[str]
    #: Given one matching file's bytes per suffix.
    calls: Callable[..., Iterator[Call]]
    suffixes: tuple[str, ...] = ("",)


SESSION_READERS: dict[str, SessionReader] = {
    "codex": SessionReader(
        re.compile(r"sessions/(?:.*/)?rollout-[^/]*\.jsonl"), _codex
    ),
    "claude-code": SessionReader(
        re.compile(
            r"sessions/projects/[^/]+/"
            r"(?:[^/]+/subagents/(?:workflows/[^/]+/)?)?[^/]+\.jsonl"
        ),
        _claude,
    ),
    "grok-build": SessionReader(
        re.compile(r"sessions/[^/]+/[^/]+/events\.jsonl"), _grok
    ),
    "antigravity-cli": SessionReader(
        re.compile(r"antigravity-conversation\.db"), _antigravity, ("", "-wal")
    ),
}

#: A path under `agent/` that a CLI saves a session in.
SESSION_FILE = "|".join(
    f"(?:{reader.pattern.pattern})" for reader in SESSION_READERS.values()
)


@dataclass(slots=True)
class TimedCalls:
    """One model's calls: how many were made, and each delay that was recorded."""

    calls: int = 0
    delays: array[float] = field(default_factory=lambda: array("d"))

    def add(self, delay: float | None) -> None:
        """Count one call."""
        self.calls += 1
        if delay is not None:
            self.delays.append(delay)


def _own_calls(calls: Iterable[Call], model: Any) -> TimedCalls:
    """The calls to the trial's *model*, else to the only model named, since a CLI may
    write an alias; none when several are. A call naming no model is kept."""
    tail = str(model).rsplit("/", 1)[-1]
    # Two models at most are kept, as a session can name a new one in every row.
    own, other = TimedCalls(), TimedCalls()
    alias = None
    matched = several = False
    for name, delay in calls:
        if name and not isinstance(name, str):
            raise ValueError("Unsupported model name")
        # Review finding (compare whole names when both have a prefix) does not hold: a
        # call can be `ge-sk-openai/gpt-6-luna` and `openai/gpt-6-luna`, so the trial's
        # own calls would drop out. None of 80 sessions read (11 committed, 69 local)
        # names two models with one last part (2026-12-23).
        short = (name or "").rsplit("/", 1)[-1]
        if short in ("", tail):
            matched = matched or short == tail
            own.add(delay)
        elif alias in (None, short):
            alias = short
            other.add(delay)
        else:
            several = True
    if matched or alias is None:
        return own
    if several:
        return TimedCalls()
    return TimedCalls(own.calls + other.calls, own.delays + other.delays)


def _percentile(ordered: list[float], percent: int) -> float:
    """Linear interpolation between ranks, as Postgres `percentile_cont` does."""
    rank = (len(ordered) - 1) * percent / 100
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (rank - low), 3)


def session_ttft(
    resolved: ResolvedTrialArtifacts,
    step_names: list[str] | None,
    model: Any,
    max_bytes: int,
) -> tuple[tuple[float, ...], int, int] | None:
    """The `TTFT_PERCENTILES` over every step's calls, the calls timed and the calls
    made; None with no timed call or a file that cannot be read. Blocking."""
    if (reader := SESSION_READERS.get(resolved.agent_name)) is None:
        return None
    files = agent_files(
        resolved, step_names, reader.pattern, reader.suffixes, max_bytes
    )
    return pooled_ttft([_timed(reader, files, model)])


def seat_session_calls(
    resolved: ResolvedTrialArtifacts,
    step: str,
    seat: str,
    files: Collection[str],
    harness: str,
    model: Any,
    budget: ReadBudget,
) -> TimedCalls | None:
    """The *model*'s calls in one agent's sessions, to pool with other steps': those of
    *files* under a step's `agent/` that its CLI saves in *seat*'s folder. Blocking."""
    from ge_api.services.trace_metrics import MAX_METRIC_FOLD_BYTES

    if not files:
        return TimedCalls()
    if (reader := SESSION_READERS.get(harness)) is None:
        return None
    home = f"{seat}/" if seat else ""
    own = [f for f in files if reader.pattern.fullmatch(f.removeprefix(home))]
    read = read_agent_files(
        resolved, step, own, reader.suffixes, MAX_METRIC_FOLD_BYTES, budget
    )
    return _timed(reader, read, model)


def _timed(
    reader: SessionReader, files: Iterable[list[bytes]], model: Any
) -> TimedCalls | None:
    """The model's calls in the selected sessions; None when one cannot be read."""
    try:
        # Review finding (cap one agent's files, bytes or calls) does not hold: a timed
        # call keeps 8 bytes, 40 while sorted, and a file is let go before the next is
        # read. The most seen on boards was 28 MB in one of 96 trials sized, and 264
        # calls in one of 208 counted (2026-12-23). Many seats share a `ReadBudget`.
        return _own_calls(chain.from_iterable(starmap(reader.calls, files)), model)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None


def pooled_ttft(
    parts: Iterable[TimedCalls | None],
) -> tuple[tuple[float, ...], int, int] | None:
    """Both percentiles over every part's calls, the calls timed and the calls made;
    None with no timed call or a part that could not be read."""
    if (pooled := pool_calls(parts)) is None or not pooled.delays:
        return None
    timed = sorted(pooled.delays)
    values = tuple(_percentile(timed, percent) for percent in TTFT_PERCENTILES)
    return values, len(timed), pooled.calls


def pool_calls(parts: Iterable[TimedCalls | None]) -> TimedCalls | None:
    """The calls of every part together, or None when one could not be read."""
    pooled = TimedCalls()
    for part in parts:
        if part is None:
            return None
        pooled.calls += part.calls
        pooled.delays.extend(part.delays)
    return pooled
