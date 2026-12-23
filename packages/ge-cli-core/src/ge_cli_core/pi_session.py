"""Fold a Pi session file into finished steps, one read of new bytes at a time."""

from __future__ import annotations

import json
import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ge_cli_core.claude_code_projection import (
    MISSING_RESULT_KEY,
    SessionPiece,
    TracingPeriods,
    mark_aborted,
)

_FALLBACK_RESULT = "[no output recorded]"
_ERROR_NOTE = "[error] tool reported failure"
_USAGE_FIELDS = ("input", "output", "cacheRead", "cacheWrite", "reasoning")
_TERMINAL_TOOL_STOPS = ("aborted", "error")


@dataclass(slots=True)
class _Line:
    """One parsed record, its byte offsets, interval, fork status and turn state."""

    event: dict[str, Any]
    start: int
    stop: int
    interval: int | None
    dropped: bool = False
    dated: bool = True
    turns: list[str | None] | None = None
    unopened: bool = False


def _instant(value: object) -> datetime | None:
    """Parse an ISO timestamp with a timezone into UTC, or None."""
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant.astimezone(UTC) if instant.tzinfo is not None else None


def _raw_lines(data: bytes, force: bool) -> list[tuple[dict[str, Any], int, int]]:
    """Read complete JSONL lines, taking a whole unterminated line only with *force*."""
    lines: list[tuple[dict[str, Any], int, int]] = []
    start = 0
    while start < len(data):
        newline = data.find(b"\n", start)
        stop = len(data) if newline < 0 else newline + 1
        raw = data[start:stop].decode("utf-8", "replace")
        if newline < 0:
            if not force:
                break
            try:
                event = json.loads(raw)
            except ValueError:
                break
        else:
            try:
                event = json.loads(raw)
            except ValueError:
                event = {}
        lines.append((event if isinstance(event, dict) else {}, start, stop))
        start = stop
    return lines


def _lines(
    data: bytes,
    periods: TracingPeriods,
    previous: int | None,
    force: bool,
    carried_cutoff: datetime | None = None,
) -> tuple[list[_Line], datetime | None]:
    """Parse lines, drop a fork's copied records, and wait for a first date."""
    parsed = _raw_lines(data, force)
    cutoff = carried_cutoff
    if parsed and parsed[0][0].get("type") == "session":
        header = parsed[0][0]
        if isinstance(header.get("parentSession"), str) and header["parentSession"]:
            cutoff = _instant(header.get("timestamp"))
    lines: list[_Line] = []
    for event, start, stop in parsed:
        instant = _instant(event.get("timestamp"))
        dropped = cutoff is not None and instant is not None and instant < cutoff
        interval, at = previous, None
        if not dropped:
            at = periods.interval(event.get("timestamp"))
            if at is not None:
                interval = previous = at
        lines.append(_Line(event, start, stop, interval, dropped, at is not None))
    if not periods.boundaries:
        return lines, cutoff
    first = next(
        (
            line.interval
            for line in lines
            if not line.dropped and line.interval is not None
        ),
        None,
    )
    if first is None:
        return [], cutoff
    for line in lines:
        if line.interval is None:
            line.interval = first
    return lines, cutoff


def _visible_group(
    intervals: list[int | None], periods: TracingPeriods, known: dict[str, Any]
) -> bool:
    """Whether a turn's records share one enabled interval opened by a prompt."""
    if not periods.boundaries:
        return True
    if len(set(intervals)) != 1 or not all(
        interval is not None and interval % 2 == 0 for interval in intervals
    ):
        return False
    return periods.shows(intervals[0], known, False)


def _finite_float(value: object) -> float | None:
    """Return a finite float for a non-bool number, or None on overflow/invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _start_interval(message: dict[str, Any], periods: TracingPeriods) -> int | None:
    """The interval when Pi started streaming *message*, when it carries ms time."""
    if not periods.boundaries:
        return None
    millis = _finite_float(message.get("timestamp"))
    if millis is None:
        return None
    return bisect_right(periods.boundaries, millis / 1000.0)


def _reply_intervals(
    turn_interval: int | None,
    start_interval: int | None,
    lines: list[_Line],
) -> list[int | None]:
    """Intervals bound to one reply: its turn, start, and lines."""
    intervals: list[int | None] = [
        line.interval if line.dated else None for line in lines
    ]
    if start_interval is not None:
        intervals.insert(0, start_interval)
    if turn_interval is not None:
        intervals.insert(0, turn_interval)
    return intervals


def _ms_iso(message: dict[str, Any]) -> str | None:
    """Convert Pi's ms message.timestamp to UTC ISO text when valid."""
    millis = _finite_float(message.get("timestamp"))
    if millis is None:
        return None
    try:
        return datetime.fromtimestamp(millis / 1000.0, UTC).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _join_text(content: object, *, strip: bool = False) -> str | None:
    """Join a message's string content or text blocks with blank lines."""
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
    else:
        return None
    if strip:
        parts = [part.strip() for part in parts if part.strip()]
    joined = "\n\n".join(part for part in parts if part)
    return joined or None


def _assistant_content(
    message: dict[str, Any],
) -> tuple[str, str | None, list[dict[str, Any]] | None]:
    """An assistant message's text, thinking and tool calls."""
    content = message.get("content")
    thinking: list[str] = []
    calls: list[dict[str, Any]] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "thinking" and isinstance(block.get("thinking"), str):
                if block["thinking"]:
                    thinking.append(block["thinking"])
            elif (
                kind == "toolCall"
                and isinstance(block.get("id"), str)
                and block["id"]
                and isinstance(block.get("name"), str)
                and block["name"]
            ):
                arguments = block.get("arguments")
                calls.append(
                    {
                        "tool_call_id": block["id"],
                        "function_name": block["name"],
                        "arguments": arguments if isinstance(arguments, dict) else {},
                    }
                )
    reasoning = "\n\n".join(thinking) or None
    return _join_text(content) or "", reasoning, calls or None


def _tool_result_text(message: dict[str, Any]) -> str:
    """A tool result's text, with the error note when the tool reported failure."""
    text = _join_text(message.get("content"), strip=True)
    if message.get("isError") is True:
        return f"{text}\n\n{_ERROR_NOTE}" if text else _ERROR_NOTE
    return text or _FALLBACK_RESULT


def _count(usage: dict[str, Any], name: str) -> int | None:
    """One non-negative integer usage count, defaulting an absent field to zero."""
    if name not in usage:
        return 0
    value = usage[name]
    if type(value) is not int or value < 0:
        return None
    return value


def _metrics(usage: object) -> dict[str, Any] | None:
    """One reply's usage in the metric and extra names the server prices from."""
    if not isinstance(usage, dict) or not any(name in usage for name in _USAGE_FIELDS):
        return None
    counts = [_count(usage, name) for name in _USAGE_FIELDS]
    if any(value is None for value in counts):
        return None
    input_tokens, output_tokens, cache_read, cache_write, reasoning_tokens = counts
    assert input_tokens is not None and output_tokens is not None
    assert cache_read is not None and cache_write is not None
    assert reasoning_tokens is not None
    extra: dict[str, Any] = {"cache_creation_input_tokens": cache_write}
    if "reasoning" in usage:
        extra["reasoning_tokens"] = reasoning_tokens
    if "cacheWrite1h" in usage:
        cache_write_1h = _count(usage, "cacheWrite1h")
        if cache_write_1h is None:
            return None
        extra["cache_creation"] = {"ephemeral_1h_input_tokens": cache_write_1h}
    result: dict[str, Any] = {
        "prompt_tokens": input_tokens + cache_read + cache_write,
        "completion_tokens": output_tokens,
        "cached_tokens": cache_read,
        "extra": extra,
    }
    cost = usage.get("cost")
    if isinstance(cost, dict):
        total = _finite_float(cost.get("total"))
        if total is not None and total > 0:
            result["cost_usd"] = total
    return result


def _make_step(
    step_id: int,
    source: str,
    timestamp: str | None,
    message: str,
    *,
    reasoning: str | None = None,
    model: str | None = None,
    calls: list[dict[str, Any]] | None = None,
    results: list[dict[str, Any]] | None = None,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one ATIF step with the shared fields and the optional details."""
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": timestamp,
        "source": source,
        "message": message,
    }
    if source == "agent":
        step["llm_call_count"] = 1
    if model:
        step["model_name"] = model
    if reasoning:
        step["reasoning_content"] = reasoning
    if calls:
        step["tool_calls"] = calls
    if results is not None:
        step["observation"] = {"results": results}
    if metrics is not None:
        step["metrics"] = metrics
    return step


def _observation(
    call: dict[str, Any],
    results: dict[str, str],
    errors: dict[str, bool],
) -> dict[str, Any]:
    """One tool call's observation, with a placeholder when no result arrived."""
    call_id = call["tool_call_id"]
    if call_id not in results:
        return {
            "source_call_id": call_id,
            "content": _FALLBACK_RESULT,
            "extra": {MISSING_RESULT_KEY: True},
        }
    observation: dict[str, Any] = {
        "source_call_id": call_id,
        "content": results[call_id],
    }
    if errors.get(call_id) is True:
        observation["extra"] = {"tool_result_is_error": True}
    return observation


def _close_pending(
    pending: dict[str, Any],
    steps: list[dict[str, Any]],
    periods: TracingPeriods,
    next_step_id: int,
    known: dict[str, Any],
) -> bool:
    """Emit the held assistant step when its turn shares one enabled interval."""
    intervals = _reply_intervals(
        pending["turn_interval"], pending["start_interval"], pending["group"]
    )
    if not _visible_group(intervals, periods, known):
        return False
    results = [
        _observation(call, pending["results"], pending["errors"])
        for call in pending["calls"]
    ]
    steps.append(
        _make_step(
            next_step_id + len(steps),
            "agent",
            pending["timestamp"],
            pending["message"],
            reasoning=pending["reasoning"],
            model=pending["model"],
            calls=pending["calls"],
            results=results,
            metrics=pending["metrics"],
        )
    )
    return True


def _saved_state(turns: list[str | None] | None, unopened: bool) -> dict[str, Any]:
    """The saved turn state, keeping an unknown turn as None."""
    state: dict[str, Any] = {}
    if turns is not None:
        state["turns"] = list(turns)
    if unopened:
        state["unopened"] = True
    return state


def project_pi_session(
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
    """Project a Pi session file from the last piece's end. `force` takes a
    trailing unanswered tool call and a whole last line with no newline."""
    # Carry fork cutoff and prompt turns across reads.
    del final, final_before
    carried_cutoff = (
        _instant(carried.get("fork_cutoff")) if isinstance(carried, dict) else None
    )
    raw_turn_ts = carried.get("turn_timestamp") if isinstance(carried, dict) else None
    turn_timestamp = raw_turn_ts if isinstance(raw_turn_ts, str) else None
    known: dict[str, Any] = {}
    raw_turns = carried.get("turns") if isinstance(carried, dict) else None
    if isinstance(raw_turns, list):
        known["turns"] = [turn if isinstance(turn, str) else None for turn in raw_turns]
    if isinstance(carried, dict) and carried.get("unopened") is True:
        known["unopened"] = True
    periods = periods or TracingPeriods()
    periods.begin(known, previous, subagent=subagent)
    turn_interval = (
        periods.interval(turn_timestamp) if turn_timestamp is not None else None
    )
    lines, cutoff = _lines(data, periods, previous, force, carried_cutoff)
    steps: list[dict[str, Any]] = []
    consumed, interval = 0, previous
    model_name: str | None = None
    pending: dict[str, Any] | None = None
    reading = dict(known)

    for index, line in enumerate(lines):
        line.turns = reading.get("turns")
        line.unopened = bool(reading.get("unopened"))
        event = {} if line.dropped else line.event
        message = event.get("message")
        if pending is not None:
            role = message.get("role") if isinstance(message, dict) else None
            if (
                event.get("type") == "message"
                and role == "toolResult"
                and isinstance(message, dict)
            ):
                call_id = message.get("toolCallId")
                if isinstance(call_id, str) and call_id in pending["call_ids"]:
                    pending["results"][call_id] = _tool_result_text(message)
                    if message.get("isError") is True:
                        pending["errors"][call_id] = True
                    pending["group"].append(line)
                    if pending["call_ids"] <= pending["results"].keys():
                        if _close_pending(
                            pending, steps, periods, next_step_id, reading
                        ):
                            model_name = pending["model"]
                        consumed, interval = line.stop, line.interval
                        pending = None
                continue
            if event.get("type") == "message" and role in ("user", "assistant"):
                if _close_pending(pending, steps, periods, next_step_id, reading):
                    model_name = pending["model"]
                consumed = line.start
                interval = lines[index - 1].interval
                pending = None
            else:
                continue

        if event.get("type") != "message" or not isinstance(message, dict):
            consumed, interval = line.stop, line.interval
            continue
        role = message.get("role")
        timestamp = event.get("timestamp")
        timestamp = timestamp if isinstance(timestamp, str) else None
        if role == "user":
            start_interval = _start_interval(message, periods)
            turn_timestamp = _ms_iso(message) or timestamp
            turn_interval = (
                periods.interval(turn_timestamp) if turn_timestamp is not None else None
            )
            periods.open_turn(reading, turn_timestamp, subagent=subagent)
            line.turns = reading.get("turns")
            line.unopened = bool(reading.get("unopened"))
            text = _join_text(message.get("content"))
            if text is not None and _visible_group(
                _reply_intervals(None, start_interval, [line]), periods, reading
            ):
                step = _make_step(next_step_id + len(steps), "user", timestamp, text)
                steps.append(step)
            consumed, interval = line.stop, line.interval
            continue
        if role != "assistant":
            consumed, interval = line.stop, line.interval
            continue
        text, reasoning, calls = _assistant_content(message)
        model = message.get("model")
        step_model = model if isinstance(model, str) and model else None
        start_interval = _start_interval(message, periods)
        metrics = _metrics(message.get("usage"))
        aborted = message.get("stopReason") == "aborted"
        if calls:
            item = {
                "timestamp": timestamp,
                "message": text,
                "reasoning": reasoning,
                "model": step_model,
                "metrics": metrics,
                "calls": calls,
                "call_ids": {call["tool_call_id"] for call in calls},
                "results": {},
                "errors": {},
                "group": [line],
                "turn_interval": turn_interval,
                "start_interval": start_interval,
            }
            if message.get("stopReason") in _TERMINAL_TOOL_STOPS:
                if _close_pending(item, steps, periods, next_step_id, reading):
                    model_name = step_model
                    if aborted:
                        mark_aborted(steps[-1])
                consumed, interval = line.stop, line.interval
                continue
            pending = item
            continue
        # Keep an empty cancelled reply to show the cancel. One with no usage is still
        # dropped: a step that cannot be priced leaves the run without a cost.
        if (
            not text
            and not reasoning
            and (
                metrics is None
                or not aborted
                and metrics["prompt_tokens"] + metrics["completion_tokens"] == 0
            )
        ):
            consumed, interval = line.stop, line.interval
            continue
        if _visible_group(
            _reply_intervals(turn_interval, start_interval, [line]), periods, reading
        ):
            step = _make_step(
                next_step_id + len(steps),
                "agent",
                timestamp,
                text,
                reasoning=reasoning,
                model=step_model,
                metrics=metrics,
            )
            if aborted:
                mark_aborted(step)
            steps.append(step)
            model_name = step_model
        consumed, interval = line.stop, line.interval

    if pending is not None and force:
        if _close_pending(pending, steps, periods, next_step_id, reading):
            model_name = pending["model"]
        consumed = lines[-1].stop
        interval = lines[-1].interval
    saved = _saved_state(known.get("turns"), bool(known.get("unopened")))
    for line in lines:
        if line.stop <= consumed:
            saved = _saved_state(line.turns, line.unopened)
    with_metrics = [
        step["metrics"] for step in steps if isinstance(step.get("metrics"), dict)
    ]
    total_tokens = (
        sum(
            metrics["prompt_tokens"] + metrics["completion_tokens"]
            for metrics in with_metrics
        )
        if with_metrics
        else None
    )
    next_carried: dict[str, Any] = {}
    if cutoff is not None:
        next_carried["fork_cutoff"] = cutoff.isoformat()
    if turn_timestamp is not None:
        next_carried["turn_timestamp"] = turn_timestamp
    next_carried.update(saved)
    return SessionPiece(
        steps=steps,
        consumed=consumed,
        next_step_id=next_step_id + len(steps),
        total_tokens=total_tokens,
        model_name=model_name,
        agent_version=None,
        interval=interval,
        carried=next_carried or None,
    )
