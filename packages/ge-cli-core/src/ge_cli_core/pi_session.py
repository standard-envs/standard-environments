"""Fold a Pi session file into finished steps, one read of new bytes at a time."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ge_cli_core.claude_code_projection import SessionPiece, TracingPeriods

_FALLBACK_RESULT = "[no output recorded]"
_ERROR_NOTE = "[error] tool reported failure"
_USAGE_FIELDS = ("input", "output", "cacheRead", "cacheWrite", "reasoning")
_TERMINAL_TOOL_STOPS = ("aborted", "error")


@dataclass(slots=True)
class _Line:
    """One parsed record, its byte offsets, tracing interval and fork status."""

    event: dict[str, Any]
    start: int
    stop: int
    interval: int | None
    dropped: bool = False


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
        interval = previous
        if not dropped:
            interval = periods.interval(event.get("timestamp"))
            if interval is not None:
                previous = interval
        lines.append(_Line(event, start, stop, interval, dropped))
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


def _visible(line: _Line, periods: TracingPeriods) -> bool:
    """Whether one record falls in an enabled tracing interval."""
    return (
        not periods.boundaries or line.interval is not None and line.interval % 2 == 0
    )


def _visible_group(lines: list[_Line], periods: TracingPeriods) -> bool:
    """Whether an assistant step and its results share one enabled interval."""
    if not periods.boundaries:
        return True
    return len({line.interval for line in lines}) == 1 and all(
        _visible(line, periods) for line in lines
    )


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
    input_tokens, output_tokens, cache_read, cache_write, _reasoning = counts
    assert input_tokens is not None and output_tokens is not None
    assert cache_read is not None and cache_write is not None
    extra: dict[str, Any] = {"cache_creation_input_tokens": cache_write}
    if "cacheWrite1h" in usage:
        cache_write_1h = _count(usage, "cacheWrite1h")
        if cache_write_1h is None:
            return None
        extra["cache_creation"] = {"ephemeral_1h_input_tokens": cache_write_1h}
    return {
        "prompt_tokens": input_tokens + cache_read + cache_write,
        "completion_tokens": output_tokens,
        "cached_tokens": cache_read,
        "extra": extra,
    }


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
        return {"source_call_id": call_id, "content": _FALLBACK_RESULT}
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
) -> bool:
    """Emit the held assistant step when every record touches an enabled interval."""
    if not _visible_group(pending["group"], periods):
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
    # Carry only the fork cutoff across reads; each reply carries its own usage.
    del subagent, final, final_before
    carried_cutoff = (
        _instant(carried.get("fork_cutoff")) if isinstance(carried, dict) else None
    )
    periods = periods or TracingPeriods()
    lines, cutoff = _lines(data, periods, previous, force, carried_cutoff)
    steps: list[dict[str, Any]] = []
    consumed, interval = 0, previous
    model_name: str | None = None
    pending: dict[str, Any] | None = None

    for index, line in enumerate(lines):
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
                        if _close_pending(pending, steps, periods, next_step_id):
                            model_name = pending["model"]
                        consumed, interval = line.stop, line.interval
                        pending = None
                continue
            if event.get("type") == "message" and role in ("user", "assistant"):
                if _close_pending(pending, steps, periods, next_step_id):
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
            text = _join_text(message.get("content"))
            if text is not None and _visible(line, periods):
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
        metrics = _metrics(message.get("usage"))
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
            }
            if message.get("stopReason") in _TERMINAL_TOOL_STOPS:
                if _close_pending(item, steps, periods, next_step_id):
                    model_name = step_model
                consumed, interval = line.stop, line.interval
                continue
            pending = item
            continue
        if (
            not text
            and not reasoning
            and (
                metrics is None
                or metrics["prompt_tokens"] + metrics["completion_tokens"] == 0
            )
        ):
            consumed, interval = line.stop, line.interval
            continue
        if _visible(line, periods):
            step = _make_step(
                next_step_id + len(steps),
                "agent",
                timestamp,
                text,
                reasoning=reasoning,
                model=step_model,
                metrics=metrics,
            )
            steps.append(step)
            model_name = step_model
        consumed, interval = line.stop, line.interval

    if pending is not None and force:
        if _close_pending(pending, steps, periods, next_step_id):
            model_name = pending["model"]
        consumed = lines[-1].stop
        interval = lines[-1].interval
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
    next_carried = {"fork_cutoff": cutoff.isoformat()} if cutoff is not None else None
    return SessionPiece(
        steps=steps,
        consumed=consumed,
        next_step_id=next_step_id + len(steps),
        total_tokens=total_tokens,
        model_name=model_name,
        agent_version=None,
        interval=interval,
        carried=next_carried,
    )
