"""What a team hub's logs say of each seat, cut to its numbers as they are read."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass, replace
from typing import Any

from ge_api.services.metric_registry import _seconds
from ge_api.services.trace_outline import mapping
from ge_core.harbor.team_evidence import (
    MessageLog,
    StepRecords,
    TeamUsageSummary,
    parse_usage,
    seat_map,
)
from ge_core.harbor.trajectory_metrics import metric_number

#: Text held while one call is read. A live call takes 293 bytes, and a list decoded
#: whole kept 420 MB for 64 MiB of them (2026-12-29). Review finding (a longer row
#: voids the log) shown invalid: a row holds names, times and counts, none near this.
ROW_CHARS = 1024 * 1024
_SPACE = re.compile(r"[ \t\r\n]*")
#: What may follow each mark of a list of objects.
_AFTER = {"": "[", "[": "{]", "{": ",]", ",": "{", "]": ""}


@dataclass(frozen=True, slots=True)
class HubSeat:
    """One seat's numbers in the logs of one hub."""

    usage: TeamUsageSummary = TeamUsageSummary()
    #: The cache writes that the hub counted.
    written: int | None = None
    wall_seconds: float | None = None
    #: Whether its total needs this step: were it in no message, had it got one, and
    #: had it sent one.
    counts: tuple[bool, bool, bool] = (True, True, True)

    def worked(self, seat: str, log: MessageLog) -> bool:
        """Whether the total of *seat* needs this step, by its message *log*."""
        silent, got, sent = self.counts
        return silent or (got and seat in log.inbound) or (sent and seat in log.senders)


def hub_usage(
    document: Mapping[str, Any], wanted: Set[str]
) -> tuple[dict[str, TeamUsageSummary | None], dict[str, int]]:
    """What a `usage.json` counted of each *wanted* seat, and the cache writes in it."""
    counted, written = {}, {}
    for seat, entry in seat_map(document.get("agents")).items():
        if seat not in wanted:
            continue
        counted[seat] = parse_usage(entry)
        tokens = mapping(entry.get("tokens"))
        wrote = [
            int(count)
            for key in ("cache_write", "cache_write_1h")
            if (count := metric_number(tokens.get(key), count=True)) is not None
        ]
        if wrote:
            written[seat] = sum(wrote)
    return counted, written


def hub_seats(
    records: StepRecords, written: Mapping[str, int], wanted: Set[str], told: bool
) -> dict[str, HubSeat]:
    """Each *wanted* seat that a step's *records* hold or can count. With *told* they
    lack a message log that is there, so each answer is asked for."""
    logs = [records.messages]
    if told:
        got, sent = dict.fromkeys(wanted, 1), wanted
        logs = [MessageLog(present=True), MessageLog(got, (), True)]
        logs.append(MessageLog({}, sent, True))
    cases = [replace(records, messages=log) for log in logs]
    found = {}
    for seat in wanted:
        answers = [case.activity(seat).counts for case in cases]
        silent, got_one, sent_one = answers if told else answers * 3
        if not (records.holds(seat) or silent or got_one or sent_one):
            continue
        life = records.lives.get(seat, {})
        launched = {
            "started_at": life.get("launch_utc"),
            "finished_at": life.get("exit_utc"),
        }
        found[seat] = HubSeat(
            records.usage.get(seat) or TeamUsageSummary(),
            written.get(seat),
            _seconds(launched),
            (silent, got_one, sent_one),
        )
    return found


def logged_calls(body: bytes) -> Iterator[dict[str, Any]]:
    """Each call of a hub's `model_calls.json`, holding one at a time; a ValueError for
    anything but a whole list of objects."""
    text, at, read, last = "", 0, 0, ""
    decode = codecs.getincrementaldecoder("utf-8")().decode
    scan = json.JSONDecoder().raw_decode
    while True:
        at = _SPACE.match(text, at).end()  # type: ignore[union-attr]
        if len(text) - at < ROW_CHARS and read < len(body):
            read, start = read + ROW_CHARS, read
            text, at = text[at:] + decode(body[start:read], read >= len(body)), 0
            continue
        mark = text[at : at + 1]
        if not mark and last == "]":
            return
        if not mark or mark not in _AFTER[last]:
            raise ValueError("model_calls.json is not a list of calls")
        last = mark
        if mark == "{":
            row, at = scan(text, at)
            yield row
        else:
            at += 1
