"""Fold a Codex session log into finished steps, one read of new bytes at a time."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from ge_cli_core.claude_code_projection import (
    SessionPiece,
    TracingPeriods,
    mark_aborted,
)
from ge_cli_core.codex_projection import IncrementalCodexProjector

#: Event records Codex writes once a reply and its tool results are all in the log.
_REPLY_ENDS = frozenset({"token_count", "task_complete", "turn_aborted"})
#: ATIF's name for each count, and Codex's own.
_COUNTS = {
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
    "cached_tokens": "cached_input_tokens",
    "cache_write_input_tokens": "cache_write_input_tokens",
}


@dataclass(slots=True)
class _Record:
    """One parsed record, its end offset and the tracing interval it was written in."""

    raw: str
    event: dict[str, Any]
    payload: dict[str, Any]
    stop: int
    interval: int | None
    visible: bool = True
    #: The turns known here, saved only once the read is done with this record.
    turns: list[str | None] | None = None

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

    @property
    def tells_of_stop(self) -> bool:
        """Whether this is the message Codex adds once the user stops a turn."""
        return self._holds("turn_aborted")

    @property
    def recaps(self) -> bool:
        """Whether this is the message Codex adds once a sub-agent finishes."""
        return self._holds("subagent_notification")

    @property
    def opens_turn(self) -> bool:
        """Whether a turn starts here. A message typed during one starts none, since
        its reply still answers the prompt before it."""
        return (
            self.event.get("type") == "event_msg"
            and self.payload.get("type") == "task_started"
        )

    def _holds(self, tag: str) -> bool:
        """Whether this is a message Codex wrote itself, wrapped in *tag*."""
        parts = self.payload.get("content") if self.is_input else None
        return any(
            isinstance(part, dict)
            and part.get("type") == "input_text"
            and isinstance(text := part.get("text"), str)
            and text.strip().startswith(f"<{tag}>")
            and text.strip().endswith(f"</{tag}>")
            for part in (parts if isinstance(parts, list) else ())
        )


def _is_injected_context(record: _Record) -> bool:
    """Whether Codex's metadata marks a user message as injected context."""
    if not record.is_input or record.payload.get("role", "user") != "user":
        return False
    meta = record.payload.get("internal_chat_message_metadata_passthrough")
    kinds = meta.get("content_item_kinds") if isinstance(meta, dict) else None
    return (
        isinstance(kinds, list)
        and bool(kinds)
        and all(
            isinstance(kind, str) and kind != "unknown" and not kind.startswith("user.")
            for kind in kinds
        )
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


def own_events(first: dict[str, Any]) -> Callable[[dict[str, Any]], bool] | None:
    """What tells a forked child's own events from the parent history copied before
    them, by the *first* event of its log; None for a log that is no fork."""
    meta = first.get("payload")
    if first.get("type") != "session_meta" or not isinstance(meta, dict):
        return None
    start = meta.get("subagent_history_start_ordinal")
    if type(start) is not int:
        return None
    return lambda event: (
        type(ordinal := event.get("ordinal")) is int and ordinal >= start
    )


def _own_records(records: list[_Record]) -> list[_Record] | None:
    """Drop the parent history a forked child's file starts with, or None while only
    that copy is there."""
    if not records or (is_own := own_events(records[0].event)) is None:
        return records
    own = [record for record in records[1:] if is_own(record.event)]
    return [records[0], *own] if own else None


def _metrics(usage: Any) -> dict[str, int] | None:
    """One reply's usage in ATIF's names, or None when the log does not give it."""
    if not isinstance(usage, dict):
        return None
    usage = {"input_tokens": None, "output_tokens": None, **usage}
    usage.setdefault("cached_input_tokens", 0)
    counts = {name: usage[key] for name, key in _COUNTS.items() if key in usage}
    if any(type(count) is not int or count < 0 for count in counts.values()):
        return None
    return counts


def _added(closing: _Record, before: int | None, cut: bool) -> dict[str, int] | None:
    """What Codex's own total shows a reply with no usage record added, or None when
    that can't be told. Codex counts nothing for a reply that is *cut*."""
    if closing.payload.get("type") != "token_count":
        return None
    nothing = dict.fromkeys(("prompt_tokens", "completion_tokens", "cached_tokens"), 0)
    info = closing.payload.get("info")
    if not isinstance(info, dict):  # Codex has counted no reply yet
        return nothing if cut else None
    total = _total(closing)
    if total is None or before is None:
        return None
    if total == before:
        return nothing
    last = _metrics(info.get("last_token_usage"))
    if last and last["prompt_tokens"] + last["completion_tokens"] == total - before:
        return last
    return None


def _total(closing: _Record) -> int | None:
    """The tokens Codex has counted in the session up to a `token_count` record."""
    info = closing.payload.get("info")
    if info is None:
        return 0
    usage = info.get("total_token_usage") if isinstance(info, dict) else None
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    return total if type(total) is int else None


def _usage(
    group: list[_Record], replied: bool, before: int | None, cut: bool
) -> dict[str, int] | None:
    """Add up a reply's usage records; without one, ask Codex's own running total."""
    kept = [r for r in group if r.event.get("type") == "token_usage_record"]
    if not kept:
        return _added(group[-1], before, cut) if replied else None
    found = [
        metrics
        for record in kept
        if (metrics := _metrics(record.payload.get("usage"))) is not None
    ]
    names = [name for name in _COUNTS if any(name in metrics for metrics in found)]
    return {n: sum(metrics.get(n, 0) for metrics in found) for n in names} or None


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
    carried: dict[str, Any] | None = None,
) -> SessionPiece:
    """Project a Codex log from the last piece's end. `final` also takes a finished
    newest reply; `force` takes it, and a last line with no newline, as they are."""
    periods = periods or TracingPeriods()
    projector = IncrementalCodexProjector(next_step_id=next_step_id)
    steps: list[dict[str, Any]] = []
    tokens: int | None = None
    consumed, interval = 0, previous
    session_model: str | None = None
    # The turn's model, Codex's own token total and the prompts, as far as `consumed`.
    known = dict(carried or {})
    periods.begin(known, previous, subagent=subagent)
    group: list[_Record] = []

    def close(cut: bool = False) -> None:
        """Send the held group whole, or drop it whole if it touches an off period."""
        nonlocal consumed, interval, tokens, session_model
        if not group:
            return
        before, model = known.get("tokens"), None
        for record in group:
            kind = record.event.get("type")
            named = record.payload.get("model")
            if kind == "session_meta":
                before = known["tokens"] = 0
                if not (record.interval or 0) % 2:
                    # It names the version before any turn, and holds no work.
                    projector.feed_line(record.raw)
            elif record.payload.get("type") == "token_count":
                known["tokens"] = _total(record)
            elif kind == "turn_context" and isinstance(named, str):
                known["model"] = named
            elif kind == "token_usage_record" and isinstance(named, str):
                model = named
        model = model or known.get("model")
        if not periods.boundaries or (
            len({record.interval for record in group}) == 1
            and all(record.visible for record in group)
        ):
            made: list[dict[str, Any]] = []
            replied = False
            for record in group:
                made += projector.feed_line(record.raw)
                replied = replied or projector.has_pending
            made += projector.feed([], finalize=True).steps
            if group[-1].tells_of_stop:  # the log names no reply, so mark this step
                mark_aborted(made[-1])
            elif made and _is_injected_context(group[-1]):
                made[-1]["source"] = "system"
            step = made[-1] if made and made[-1]["source"] == "agent" else None
            if step and model:
                step["model_name"] = model
            usage = _usage(group, replied, before, cut)
            if usage is not None:
                tokens = (tokens or 0) + usage["prompt_tokens"]
                tokens += usage["completion_tokens"]
                if step:
                    written = usage.keys() & {"cache_write_input_tokens"}
                    extra = {name: usage.pop(name) for name in written}
                    step["metrics"] = {**usage, **({"extra": extra} if extra else {})}
            steps.extend(made)
            if made and made[-1]["source"] != "system":
                # A later turn's record, and a hook's text under it, precede its prompt.
                session_model = known.get("model") or session_model
        consumed, interval = group[-1].stop, group[-1].interval
        if group[-1].turns is not None:
            known["turns"] = group[-1].turns
            known.pop("unopened", None)
        group.clear()

    records = _own_records(list(_records(data, periods, previous, force)))
    dated = any(record.interval is not None for record in records or [])
    if records is None or (periods.boundaries and not dated):
        # Wait for the child's first own record, or a date that says on or off.
        records = []
    reading = dict(known)  # ahead of `known` while a reply is held
    for index, record in enumerate(records):
        if record.opens_turn:
            now = record.event.get("timestamp")
            periods.open_turn(reading, now, subagent=subagent)
        elif "turns" not in reading and (record.recaps or record.ends_reply):
            # Work before any turn: nothing says when it began.
            periods.open_turn(reading, None, subagent=subagent)
        at = periods.interval(record.event.get("timestamp"))
        record.visible = periods.shows(at, reading, record.recaps)
        record.turns = reading.get("turns")
        if record.is_input:
            close()
        group.append(record)
        if record.is_input or record.ends_reply:
            after = records[index + 1 : index + 2]
            close(cut=bool(after) and after[0].tells_of_stop)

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
        model_name=session_model,
        agent_version=None if version == "unknown" else version,
        interval=interval,
        carried=known,
    )
