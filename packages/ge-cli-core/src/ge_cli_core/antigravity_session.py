"""Project Antigravity records while tracking switches and idle boundaries."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ge_cli_core.claude_code_projection import (
    MISSING_RESULT_KEY,
    SessionPiece,
    TracingPeriods,
    mark_aborted,
)

_FALLBACK_RESULT = "[no output recorded]"
_ERROR_NOTE = "[error] tool reported failure"


def _result(call_id: str, event: dict[str, Any]) -> dict[str, Any]:
    """Format one paired GENERIC record as an ATIF observation result."""
    text = event.get("content") if isinstance(event.get("content"), str) else ""
    err = event.get("error") if isinstance(event.get("error"), str) else ""
    code = event.get("exit_code")
    failed = (
        event.get("status") in ("ERROR", "FAILED")
        or bool(err)
        or (type(code) is int and code != 0)
    )
    extra = {k: event[k] for k in ("status", "error", "exit_code") if k in event}
    if failed:
        text = f"{text or err}\n\n{_ERROR_NOTE}" if (text or err) else _ERROR_NOTE
        extra["tool_result_is_error"] = True
    # Review #4529, shown invalid: viewers tell a missing result by
    # `extra.tool_result_missing` (set only in `emit`), never by `_FALLBACK_RESULT`,
    # and the Claude Code, Pi and Grok readers use the same fallback for empty output.
    body = text or _FALLBACK_RESULT
    out: dict[str, Any] = {"source_call_id": call_id, "content": body}
    return {**out, "extra": extra} if extra else out


@dataclass(frozen=True, slots=True, kw_only=True)
class AntigravityPiece(SessionPiece):
    """A projected piece and the privacy state at its acknowledged boundary."""

    saved: dict[str, Any]
    held: bool


def advance_privacy(
    state: dict[str, Any],
    event: str,
    position: int,
    *,
    boundary: int | None = None,
) -> bool:
    """Apply one ordered event and report whether a record may be sent."""
    if event == "switch":
        if position > state["idle_boundary"]:
            state["held"] = True
        state["switches"] += 1
    elif event == "idle":
        mark = position if boundary is None else boundary
        state["idle_boundary"] = max(state["idle_boundary"], mark)
        if state.get("last_record_start", -1) < mark:
            state["held"] = False
    elif event == "record":
        state["last_record_start"] = position
    return state["switches"] % 2 == 0 and not state["held"]


def _record_idle_stop(
    history: list[dict[str, Any]], stop: dict[str, int], *, cleared: bool
) -> None:
    """Keep hold-releasing stops and the latest non-clearing stop per generation."""
    entry: dict[str, Any] = {
        "boundary": stop["boundary"],
        "generation": stop["generation"],
    }
    if cleared:
        entry["cleared"] = True
    else:
        history[:] = [
            item
            for item in history
            if item.get("cleared") or item["generation"] != stop["generation"]
        ]
    history.append(entry)


def reset_antigravity_saved(saved: dict[str, Any], keep_stops: bool) -> dict[str, Any]:
    """Return fresh saved state, keeping known idle stops only when rewinding."""
    if not keep_stops:
        return {}
    seen: set[tuple[int, int]] = set()
    merged: list[dict[str, int]] = []
    for key in ("idle_history", "idle_stops"):
        for item in saved.get(key, []):
            if not isinstance(item, dict):
                continue
            boundary, generation = item.get("boundary"), item.get("generation")
            if type(boundary) is int and type(generation) is int:
                pair = (boundary, generation)
                if pair not in seen:
                    seen.add(pair)
                    merged.append({"boundary": boundary, "generation": generation})
    merged.sort(key=lambda item: (item["boundary"], item["generation"]))
    return {"idle_stops": merged}


def project_antigravity_session(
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
    privacy: dict[str, Any] | None = None,
    idle_stops: list[dict[str, int]] | None = None,
    idle_history: list[dict[str, Any]] | None = None,
    start_offset: int = 0,
    tail: bool = True,
) -> AntigravityPiece:
    """Replay records, switches and idle stops in order without persisting text."""
    # Privacy and idle wakes live in saved session state, not the carry-forward field.
    del subagent, carried
    periods = periods or TracingPeriods()
    state = dict(
        privacy
        or {
            "idle_boundary": 0,
            "held": False,
            "switches": 0,
            "last_record_start": start_offset - 1,
        }
    )
    state.setdefault("last_record_start", start_offset - 1)
    stops = sorted(
        idle_stops or [], key=lambda item: (item["boundary"], item["generation"])
    )
    history = [dict(item) for item in (idle_history or [])]
    steps: list[dict[str, Any]] = []
    consumed = 0
    tokens: int | None = None
    model: str | None = None
    interval = previous
    pending: tuple[dict[str, Any], int, dict[int, dict[str, Any]]] | None = None
    held_mark: Any = None

    def emit(step: dict[str, Any] | None = None) -> None:
        """Append *step*, or close the held tool-calling reply with missing marks."""
        nonlocal next_step_id, tokens, model, pending
        if step is None:
            if pending is None:
                return
            step, _, results = pending
            miss = {"content": _FALLBACK_RESULT, "extra": {MISSING_RESULT_KEY: True}}
            obs = [
                results.get(i) or {"source_call_id": c["tool_call_id"], **miss}
                for i, c in enumerate(step["tool_calls"])
            ]
            step["observation"] = {"results": obs}
            pending = None
        step["step_id"] = next_step_id
        if isinstance(step.get("model_name"), str):
            model = step["model_name"]
        # Review note: the session total sums reported usage; replies with
        # no usage do not add tokens, as in the Claude Code projector.
        if isinstance(m := step.get("metrics"), dict):
            tokens = (tokens or 0) + m["prompt_tokens"] + m["completion_tokens"]
        steps.append(step)
        next_step_id += 1

    def switches_to(count: int, position: int) -> None:
        """Apply every unseen switch at the current record boundary."""
        while state["switches"] < count:
            advance_privacy(state, "switch", position)

    def stops_to(position: int, count: int) -> None:
        """Apply known idle stops at or before this position in switch order."""
        while (
            stops
            and stops[0]["boundary"] <= position
            and stops[0]["generation"] <= count
        ):
            stop = stops.pop(0)
            if (
                stop["generation"] < state["switches"]
                or state["last_record_start"] >= stop["boundary"]
            ):
                continue
            switches_to(stop["generation"], position)
            was_held = state["held"]
            advance_privacy(state, "idle", position, boundary=stop["boundary"])
            _record_idle_stop(history, stop, cleared=was_held)

    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        before = (dict(state), list(stops), list(history), interval, consumed)
        position = start_offset + consumed
        consumed += len(raw)
        try:
            event = json.loads(raw)
            timestamp = event.get("created_at")
            current = periods.interval(timestamp)
            instant = datetime.fromisoformat(timestamp).timestamp()
            fractional = bool(re.search(r"[Tt ]\d{2}:\d{2}:\d{2}[.,]\d", timestamp))
            uncertain = any(
                instant == boundary if fractional else instant <= boundary < instant + 1
                for boundary in periods.boundaries
            )
        except (ValueError, TypeError, AttributeError, OverflowError):
            current = None
            instant = None
            event = {}
        if current is None:
            emit()
            state["last_record_start"] = position
            if not periods.boundaries:
                continue
            current = len(periods.boundaries)
            switches_to(current, position)
            state["held"] = True
            continue
        stops_to(position, current)
        if current < state["switches"]:
            emit()
            state["last_record_start"] = position
            state["held"] = True
            continue
        switches_to(current, position)
        if uncertain:
            state["held"] = True
        interval = current
        if not advance_privacy(state, "record", position):
            emit()
            continue
        kind = event.get("type")
        if kind not in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"):
            emit()
            continue
        if pending is not None:
            p_step, base, results = pending
            idx, p_calls = event.get("step_index"), p_step["tool_calls"]
            slot = idx - base - 1 if kind == "GENERIC" and type(idx) is int else -1
            if 0 <= slot < len(p_calls) and slot not in results:
                results[slot] = _result(p_calls[slot]["tool_call_id"], event)
                if event.get("status") == "CANCELED":
                    mark_aborted(p_step)
                if len(results) == len(p_calls):
                    emit()
                continue
            emit()
        source = {"USER_INPUT": "user", "PLANNER_RESPONSE": "agent"}.get(kind, "system")
        message = event.get("content")
        step: dict[str, Any] = {
            "step_id": next_step_id,
            "timestamp": event.get("created_at"),
            "source": source,
            "message": message if isinstance(message, str) else "",
        }
        if source == "agent":
            step["llm_call_count"] = 1
            if isinstance(event.get("model"), str):
                step["model_name"] = event["model"]
            if isinstance(event.get("thinking"), str) and event["thinking"]:
                step["reasoning_content"] = event["thinking"]
            calls = event.get("tool_calls")
            if isinstance(calls, list):
                step["tool_calls"] = [
                    {
                        "tool_call_id": f"{event.get('step_index')}-{index}",
                        "function_name": call["name"],
                        "arguments": call.get("args", {}),
                    }
                    for index, call in enumerate(calls)
                    if isinstance(call, dict) and isinstance(call.get("name"), str)
                ]
                if not step["tool_calls"]:
                    del step["tool_calls"]
            counts = (event.get("input_tokens"), event.get("output_tokens"))
            if all(type(count) is int and count >= 0 for count in counts):
                prompt, completion = counts
                cached = event.get("cache_read_tokens")
                # Six scratch sessions showed input excludes cache: adding the two
                # kept each prompt above the previous prompt plus its output.
                if type(cached) is int and cached >= 0:
                    prompt += cached
                metrics = {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "extra": {},
                }
                if type(cached) is int and cached >= 0:
                    metrics["cached_tokens"] = cached
                step["metrics"] = metrics
        elif source == "system":
            step["extra"] = {
                key: event[key]
                for key in ("status", "error", "exit_code")
                if key in event
            }
        if event.get("status") == "CANCELED":
            mark_aborted(step)
        if (
            source == "agent"
            and isinstance(raw_calls := event.get("tool_calls"), list)
            and len(step.get("tool_calls", ())) == len(raw_calls) > 0
            and type(idx := event.get("step_index")) is int
        ):
            pending, held_mark = (step, idx, {}), before
            continue
        emit(step)
    position = start_offset + consumed
    at_idle = any(
        s["boundary"] == position
        and state["switches"] <= s["generation"] <= len(periods.boundaries)
        for s in stops
    )
    stopped = final and (final_before is None or consumed <= final_before)
    ready = consumed == len(data) and (stopped or at_idle)
    if pending is not None and (force or ready):
        emit()
    if tail:
        stops_to(position, len(periods.boundaries))
        switches_to(len(periods.boundaries), position)
    is_held = state["held"]
    if pending is not None:
        state, stops, history, interval, consumed = held_mark
    return AntigravityPiece(
        steps,
        consumed,
        next_step_id,
        tokens,
        model,
        None,
        interval,
        saved={"privacy": state, "idle_stops": stops, "idle_history": history},
        held=is_held,
    )
