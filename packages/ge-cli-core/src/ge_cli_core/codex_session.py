"""Fold a Codex session log into finished steps, one read of new bytes at a time."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ge_cli_core.claude_code_projection import SessionPiece, TracingPeriods
from ge_cli_core.codex_projection import IncrementalCodexProjector

#: Event records Codex writes once a reply and its tool results are all in the log.
_REPLY_ENDS = frozenset({"token_count", "task_complete", "turn_aborted"})


@dataclass(slots=True)
class _Record:
    """One parsed record, its end offset and the tracing interval it was written in."""

    raw: str
    event: dict[str, Any]
    payload: dict[str, Any]
    stop: int
    interval: int | None

    @property
    def is_input(self) -> bool:
        """Whether this is a message to the model, which closes any reply before it."""
        return (
            self.event.get("type") == "response_item"
            and self.payload.get("type") == "message"
            and self.payload.get("role") != "assistant"
        )

    @property
    def ends_reply(self) -> bool:
        """Whether nothing more of the current reply can follow this record."""
        return (
            self.event.get("type") == "event_msg"
            and self.payload.get("type") in _REPLY_ENDS
        )


def _records(
    data: bytes, periods: TracingPeriods, previous: int | None, force: bool
) -> Iterator[_Record]:
    """Read complete lines; *force* also takes a whole last line with no newline."""
    start = 0
    while start < len(data):
        newline = data.find(b"\n", start)
        stop = len(data) if newline < 0 else newline + 1
        raw = data[start:stop].decode("utf-8", "replace")
        try:
            event = json.loads(raw)
        except ValueError:
            event = {}
            if newline < 0:
                return
        if newline < 0 and not force:
            return
        if not isinstance(event, dict):
            event = {}
        payload = event.get("payload")
        interval = periods.interval(event.get("timestamp"))
        previous = previous if interval is None else interval
        yield _Record(
            raw, event, payload if isinstance(payload, dict) else {}, stop, previous
        )
        start = stop


def _own_records(records: list[_Record]) -> list[_Record] | None:
    """Drop the parent history a forked child's file starts with, or None while only
    that copy is there."""
    first = records[0] if records else None
    if first is None or first.event.get("type") != "session_meta":
        return records
    start = first.payload.get("subagent_history_start_ordinal")
    if type(start) is not int:
        return records
    own = [
        record
        for record in records[1:]
        if type(ordinal := record.event.get("ordinal")) is int and ordinal >= start
    ]
    return [first, *own] if own else None


def _metrics(usage: Any) -> dict[str, int] | None:
    """One reply's usage in ATIF's names, or None when the log does not give it."""
    if not isinstance(usage, dict):
        return None
    counts = [
        usage.get("input_tokens"),
        usage.get("output_tokens"),
        usage.get("cached_input_tokens", 0),
    ]
    if any(type(count) is not int or count < 0 for count in counts):
        return None
    return dict(
        zip(
            ("prompt_tokens", "completion_tokens", "cached_tokens"), counts, strict=True
        )
    )


def _usage(group: list[_Record], replied: bool) -> dict[str, int] | None:
    """Add up a group's usage records; older logs have it on the closing record only."""
    found = [
        metrics
        for record in group
        if record.event.get("type") == "token_usage_record"
        and (metrics := _metrics(record.payload.get("usage"))) is not None
    ]
    if not found and replied:
        info = group[-1].payload.get("info")
        last = info.get("last_token_usage") if isinstance(info, dict) else None
        if (metrics := _metrics(last)) is not None:
            found = [metrics]
    if not found:
        return None
    return {name: sum(metrics[name] for metrics in found) for name in found[0]}


def project_codex_session(
    data: bytes,
    *,
    next_step_id: int = 1,
    subagent: bool = False,
    final: bool = False,
    final_before: int | None = None,
    force: bool = False,
    periods: TracingPeriods | None = None,
    previous: int | None = None,
) -> SessionPiece:
    """Project a Codex log from the last piece's end. `final` also takes a finished
    newest reply; `force` takes it, and a last line with no newline, as they are."""
    del subagent  # a child's file marks its own copied history
    periods = periods or TracingPeriods()
    projector = IncrementalCodexProjector(next_step_id=next_step_id)
    steps: list[dict[str, Any]] = []
    tokens: int | None = None
    consumed, interval = 0, previous
    group: list[_Record] = []

    def close() -> None:
        """Send the held group whole, or drop it whole if it touches an off period."""
        nonlocal consumed, interval, tokens
        if not group:
            return
        kinds = {record.interval for record in group}
        if not periods.boundaries or (
            len(kinds) == 1
            and all(kind is not None and kind % 2 == 0 for kind in kinds)
        ):
            made: list[dict[str, Any]] = []
            replied = False
            for record in group:
                made += projector.feed_line(record.raw)
                replied = replied or projector.has_pending
            made += projector.feed([], finalize=True).steps
            usage = _usage(group, replied)
            if usage is not None:
                tokens = (tokens or 0) + usage["prompt_tokens"]
                tokens += usage["completion_tokens"]
                if made and made[-1]["source"] == "agent":
                    # The server prices a step only when `extra` is there too.
                    made[-1]["metrics"] = {**usage, "extra": {}}
            steps.extend(made)
        consumed, interval = group[-1].stop, group[-1].interval
        group.clear()

    records = _own_records(list(_records(data, periods, previous, force)))
    dated = any(record.interval is not None for record in records or [])
    if records is None or (periods.boundaries and not dated):
        # Wait for the child's first own record, or a date that says on or off.
        records = []
    for record in records:
        if record.is_input:
            close()
        group.append(record)
        if record.is_input or record.ends_reply:
            close()

    probe = IncrementalCodexProjector()
    for record in group:
        probe.feed_line(record.raw)
    answered = probe.pending_call_by_id.keys() <= probe.pending_tool_results.keys()
    # A half-written last line may still belong to the held reply.
    whole = not group or group[-1].stop == len(data)
    stopped = final and whole and (final_before is None or consumed < final_before)
    if force or not probe.has_pending or (stopped and answered):
        close()

    version = projector.agent_version
    return SessionPiece(
        steps=steps,
        consumed=consumed,
        next_step_id=projector.next_step_id,
        total_tokens=tokens,
        model_name=projector.model_name,
        agent_version=None if version == "unknown" else version,
        interval=interval,
    )
