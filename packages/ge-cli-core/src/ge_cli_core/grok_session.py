"""Fold a Grok terminal transcript and hook tool results into finished ATIF steps."""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ge_cli_core.claude_code_projection import (
    MISSING_RESULT_KEY,
    SessionPiece,
    TracingPeriods,
    mark_aborted,
)

_FALLBACK_RESULT = "[no output recorded]"


@dataclass(frozen=True, slots=True)
class GrokToolResult:
    """One masked tool result kept on disk until joined and confirmed."""

    content: str
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class GrokTurnEntry:
    """One `[pos, prompt_ts, stop_ts, prompt id?]` entry; `stop_ts` None while open."""

    pos: int
    prompt_ts: float
    stop_ts: float | None = None
    prompt: str | None = None


@dataclass(slots=True)
class _Record:
    """One parsed Grok JSONL record and its byte span inside the current slice."""

    role: str
    message: dict[str, Any]
    start: int
    stop: int


@dataclass(slots=True)
class _Turn:
    """One prompt and its assistant records, or a mid-turn assistant continuation."""

    starts_with_user: bool
    records: list[_Record]


def format_grok_tool_result(tool_result: Any, *, error: Any = None) -> tuple[str, bool]:
    """Render a Grok hook `toolResult` or failure `error` as `(text, is_error)`."""
    if error is not None:
        text = (
            error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
        )
        return text or _FALLBACK_RESULT, True
    if isinstance(tool_result, str):
        return tool_result, False
    if isinstance(tool_result, dict):
        kind = tool_result.get("type")
        if kind == "Bash":
            code = tool_result.get("exit_code")
            is_err = type(code) is int and code != 0
            if isinstance(pf := tool_result.get("pre_formatted"), str) and pf:
                return pf, is_err
            raw = tool_result.get("output")
            if isinstance(raw, list) and all(
                type(b) is int and 0 <= b <= 255 for b in raw
            ):
                out = bytes(raw).decode("utf-8", "replace").rstrip("\n")
                if is_err:
                    out = f"{out}\n[exit_code] {code}" if out else f"[exit_code] {code}"
                return out or _FALLBACK_RESULT, is_err
            if isinstance(op := tool_result.get("output_for_prompt"), str) and op:
                return op, is_err
            return json.dumps(tool_result, ensure_ascii=False), is_err
        if kind == "ReadFile":
            fc = tool_result.get("FileContent")
            if isinstance(fc, dict) and isinstance(fc.get("content"), str):
                return fc["content"], False
        return json.dumps(tool_result, ensure_ascii=False), False
    if tool_result is None:
        return _FALLBACK_RESULT, False
    return json.dumps(tool_result, ensure_ascii=False), False


def record_turn_event(row: dict[str, Any], wake: dict[str, Any]) -> bool:
    """Record an entry per prompt, plus its id if sent; Stop closes the latest open."""
    ts = wake.get("ts")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return False
    kind = wake.get("kind")
    if kind == "UserPromptSubmit":
        # Review: Grok 2.0.25 omitted transcriptPath on the first prompt and after
        # /clear, both at byte zero. Second, queued and resumed prompts had a path.
        pos = wake.get("pos")
        if "fingerprint" in wake or "grok_marks" in row:
            marks = row.setdefault("grok_marks", [None] * len(row.get("turns", [])))
            marks.append(wake.get("fingerprint"))
        entry: list[Any] = [0 if pos is None else int(pos), float(ts), None]
        if isinstance(prompt := wake.get("prompt"), str) and prompt:
            entry.append(prompt)
        row.setdefault("turns", []).append(entry)
        return True
    if kind == "Stop":
        # Review #4409 (5023260586), invalid: Grok 2.0.25 fires stop(end_turn)
        # before a queued user_prompt_submit (39 ms in capture), so entry[1] < ts
        # excludes racing queued prompts while reversed() avoids closing killed turns.
        turns = row.get("turns")
        if isinstance(turns, list):
            for entry in reversed(turns):
                if (
                    isinstance(entry, list)
                    and len(entry) in (3, 4)
                    and entry[2] is None
                    and float(entry[1]) < float(ts)
                ):
                    entry[2] = float(ts)
                    if type(wake.get("pos")) is int:
                        row.setdefault("grok_stops", {})[str(float(ts))] = wake["pos"]
                    return True
    return False


def _parse_records(data: bytes, *, force: bool) -> tuple[list[_Record], int, bool]:
    """Parse complete JSONL records; return `(records, complete_end, has_partial)`."""
    records: list[_Record] = []
    start = 0
    while start < len(data):
        newline = data.find(b"\n", start)
        if newline < 0 and not force:
            return records, start, True
        stop = len(data) if newline < 0 else newline + 1
        try:
            obj = json.loads(data[start:stop].decode("utf-8", "replace"))
        except ValueError:
            if newline < 0:
                return records, start, True
            start = stop
            continue
        if (
            isinstance(obj, dict)
            and obj.get("role") in ("user", "assistant")
            and isinstance(obj.get("message"), dict)
        ):
            records.append(_Record(obj["role"], obj["message"], start, stop))
        start = stop
    return records, start, False


def grok_prompts(data: bytes, start: int) -> list[tuple[int, int, set[str]]]:
    """Locate complete user records and match their text to transient submit marks."""
    records, _, _ = _parse_records(data, force=True)
    prompts = []
    for rec in records:
        if rec.role != "user":
            continue
        step = _step_from_record(rec, step_id=0, results={})
        text = step["message"] if step else ""
        marks = {hashlib.sha256(text.encode()).hexdigest()}
        query = text.partition("<user_query>")[2].removeprefix("\n")
        # A typed tag can occur inside the query or again in attached metadata.
        closing = r"\n</user_query>(?=\Z|\n<(?!user_query>)[\w.:-]+>)"
        digest = hashlib.sha256()
        offset = 0
        for end in re.finditer(closing, query):
            digest.update(query[offset : end.start()].encode())
            marks.add(digest.hexdigest())
            offset = end.start()
        prompts.append((start + rec.start, start + rec.stop, marks))
    return prompts


def _tool_call_ids(message: dict[str, Any]) -> list[str]:
    """Return every tool_use id carried by an assistant record."""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        b["id"]
        for b in content
        if isinstance(b, dict)
        and b.get("type") == "tool_use"
        and isinstance(b.get("id"), str)
        and isinstance(b.get("name"), str)
    ]


def _entry_private(entry: GrokTurnEntry, periods: TracingPeriods) -> bool:
    """True when off at prompt_ts or a switch falls before stop_ts (or while open)."""
    boundaries = periods.boundaries
    idx = bisect_right(boundaries, entry.prompt_ts)
    if idx % 2 == 1:
        return True
    return idx < len(boundaries) and (
        entry.stop_ts is None or boundaries[idx] <= entry.stop_ts
    )


def grok_turn_tokens(usage: Any) -> dict[str, tuple[int, str | None]]:
    """Tokens and model of each finished turn in Grok's `usage.json`, by prompt id."""
    turns = usage.get("turns") if isinstance(usage, dict) else None
    found: dict[str, tuple[int, str | None]] = {}
    for turn in turns if isinstance(turns, list) else ():
        if not isinstance(turn, dict):
            continue
        prompt, tokens = turn.get("turnId"), turn.get("totalTokens")
        model = turn.get("primaryModelId")
        if isinstance(prompt, str) and type(tokens) is int and tokens >= 0:
            found[prompt] = (tokens, model if isinstance(model, str) else None)
    return found


def shown_grok_prompts(
    prompts: Collection[str],
    *,
    turns: Sequence[GrokTurnEntry],
    periods: TracingPeriods,
    before: int | None = None,
) -> list[str]:
    """Those of *prompts* whose text can be sent. One submitted at or after byte
    *before* belongs to the next run. After a switch, only a stopped turn counts."""
    entries = {entry.prompt: entry for entry in turns}
    return [
        prompt
        for prompt in prompts
        if (
            not periods.boundaries
            if (entry := entries.get(prompt)) is None
            else (before is None or entry.pos < before)
            and not (
                periods.boundaries
                and (entry.stop_ts is None or _entry_private(entry, periods))
            )
        )
    ]


def _user_cancelled(entry: GrokTurnEntry, cancels: Mapping[str, float]) -> bool:
    """True when the user cancelled this prompt and its turn had not stopped before."""
    at = cancels.get(entry.prompt) if entry.prompt else None
    return at is not None and (entry.stop_ts is None or entry.stop_ts >= at)


def _cut_short(record: _Record, results: Mapping[str, GrokToolResult]) -> bool:
    """True for a reply a cancel can cut: it calls no tool, or a call has no result."""
    ids = _tool_call_ids(record.message)
    unanswered = not ids or any(cid not in results for cid in ids)
    return record.role == "assistant" and unanswered


def _matching_entries(
    turn: _Turn,
    *,
    turns: Sequence[GrokTurnEntry],
    base_offset: int,
    last_user_pos: int | None = None,
) -> list[GrokTurnEntry]:
    """Return the prompt entries covering *turn*."""
    if turn.starts_with_user:
        abs_start = base_offset + turn.records[0].start
        abs_end = base_offset + turn.records[0].stop
        return [e for e in turns if abs_start <= e.pos <= abs_end]
    floor = last_user_pos if last_user_pos is not None else 0
    anchor = max((e.pos for e in turns if floor <= e.pos <= base_offset), default=None)
    return [e for e in turns if e.pos == anchor] if anchor is not None else []


def _step_from_record(
    record: _Record, *, step_id: int, results: Mapping[str, GrokToolResult]
) -> dict[str, Any] | None:
    """Convert one Grok user or assistant record into an ATIF step dict."""
    content = record.message.get("content")
    if record.role == "user":
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n\n".join(
                b["text"]
                for b in content
                if isinstance(b, dict)
                and b.get("type") == "text"
                and isinstance(b.get("text"), str)
            )
        else:
            return None
        if not text:
            return None
        return {
            "step_id": step_id,
            "timestamp": None,
            "source": "user",
            "message": text,
        }

    texts = [content] if isinstance(content, str) and content else []
    thinking: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str) and block["text"]:
            texts.append(block["text"])
        elif (
            kind == "thinking"
            and isinstance(block.get("thinking"), str)
            and block["thinking"]
        ):
            thinking.append(block["thinking"])
        elif (
            kind == "tool_use"
            and isinstance(block.get("id"), str)
            and isinstance(block.get("name"), str)
        ):
            args = block.get("input")
            calls.append(
                {
                    "tool_call_id": block["id"],
                    "function_name": block["name"],
                    "arguments": args if isinstance(args, dict) else {},
                }
            )
    if not (texts or thinking or calls):
        return None
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": None,
        "source": "agent",
        "message": "\n\n".join(texts),
        "llm_call_count": 1,
    }
    if thinking:
        step["reasoning_content"] = "\n\n".join(thinking)
    if calls:
        step["tool_calls"] = calls
        obs_list: list[dict[str, Any]] = []
        for call in calls:
            cid = call["tool_call_id"]
            if (found := results.get(cid)) is not None:
                obs: dict[str, Any] = {"source_call_id": cid, "content": found.content}
                if found.is_error:
                    obs["extra"] = {"tool_result_is_error": True}
            else:
                obs = {
                    "source_call_id": cid,
                    "content": _FALLBACK_RESULT,
                    "extra": {MISSING_RESULT_KEY: True},
                }
            obs_list.append(obs)
        step["observation"] = {"results": obs_list}
    return step


def extract_grok_call_ids(data: bytes) -> set[str]:
    """Return every `tool_use` call id present in complete JSONL lines of *data*."""
    records, _, _ = _parse_records(data, force=True)
    return {
        cid
        for rec in records
        if rec.role == "assistant"
        for cid in _tool_call_ids(rec.message)
    }


def last_grok_user_start(data: bytes) -> int | None:
    """Return the relative byte start of the last complete user record in *data*."""
    records, _, _ = _parse_records(data, force=True)
    for rec in reversed(records):
        if rec.role == "user":
            return rec.start
    return None


def last_grok_user_run(
    data: bytes, base_offset: int, prior: tuple[int, int, int] | None = None
) -> tuple[int, int, int] | None:
    """Track the last user run `(start, end, count)`, keeping it across its replies."""
    records, _, _ = _parse_records(data, force=True)
    if not records:
        if prior and prior[1] == base_offset:
            return (prior[0], base_offset + len(data), prior[2])
        return prior
    last_u = next(
        (i for i in range(len(records) - 1, -1, -1) if records[i].role == "user"), None
    )
    if last_u is None:
        return prior
    first_u = last_u
    while first_u > 0 and records[first_u - 1].role == "user":
        first_u -= 1
    end = (
        base_offset + len(data)
        if last_u == len(records) - 1
        else base_offset + records[last_u].stop
    )
    count = last_u - first_u + 1
    if first_u == 0 and prior and prior[1] == base_offset:
        return (prior[0], end, prior[2] + count)
    return (base_offset + records[first_u].start, end, count)


def _user_runs(
    groups: Sequence[_Turn],
    *,
    turns: Sequence[GrokTurnEntry],
    base_offset: int,
    user_run: tuple[int, int, int] | None,
) -> dict[int, tuple[int, bool]]:
    """Map each checked group index to `(run_end_idx, has_enough_entries)`."""
    runs: dict[int, tuple[int, bool]] = {}
    i = 0
    if groups and not groups[0].starts_with_user:
        if user_run and base_offset > 0:
            start, end, needed = user_run
            runs[0] = (0, sum(1 for e in turns if start <= e.pos <= end) >= needed)
        i = 1
    while i < len(groups):
        j = i
        while j + 1 < len(groups) and len(groups[j].records) == 1:
            j += 1
        start = base_offset + groups[i].records[0].start
        end = base_offset + groups[j].records[0].stop
        needed = j - i + 1
        if i == 0 and user_run and base_offset > 0 and user_run[1] == base_offset:
            start, needed = user_run[0], needed + user_run[2]
        enough = sum(1 for e in turns if start <= e.pos <= end) >= needed
        for k in range(i, j + 1):
            runs[k] = (j, enough)
        i = j + 1
    return runs


def _decode_user_run(raw: Any) -> tuple[int, int, int] | None:
    """Decode saved `[start, end, count]` last user-record run state."""
    if isinstance(raw, list) and len(raw) == 3 and all(type(v) is int for v in raw):
        return (raw[0], raw[1], raw[2])
    return None


def project_grok_session(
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
    results: Mapping[str, GrokToolResult] | None = None,
    turns: Sequence[GrokTurnEntry] = (),
    step_ends: list[int] | None = None,
    exact_turns: bool = False,
    base_offset: int = 0,
    cancels: Mapping[str, float] | None = None,
) -> SessionPiece:
    """Hold mutable records and unanswered calls until a later record and results
    arrive or a stop or forced flush covers them."""
    # The hooks store turns, results and cancels separately; carried holds user marks.
    del subagent, previous
    known = dict(carried or {})
    if base_offset == 0:
        known.pop("last_user_pos", None)
        known.pop("user_run", None)
    raw_lu = known.get("last_user_pos")
    last_user_pos = raw_lu if type(raw_lu) is int else None
    user_run = _decode_user_run(known.get("user_run"))
    periods, joined = periods or TracingPeriods(), results or {}
    records, complete_end, has_partial = _parse_records(data, force=force)
    groups: list[_Turn] = []
    for rec in records:
        if rec.role == "user":
            groups.append(_Turn(True, [rec]))
        elif groups:
            groups[-1].records.append(rec)
        else:
            groups.append(_Turn(False, [rec]))

    steps: list[dict[str, Any]] = []
    step_id, consumed = next_step_id, 0
    whole, all_ready = not has_partial, True

    runs = _user_runs(groups, turns=turns, base_offset=base_offset, user_run=user_run)
    for t_idx, turn in enumerate(groups):
        is_last = t_idx == len(groups) - 1
        run_end_idx, run_known = runs.get(t_idx, (t_idx, True))
        # A text-matched submit belongs to a particular line even in an adjacent run.
        run_known = run_known or exact_turns
        matched = (
            _matching_entries(
                turn, turns=turns, base_offset=base_offset, last_user_pos=last_user_pos
            )
            if run_known
            else []
        )
        if (
            not force
            and turn.starts_with_user
            and periods.boundaries
            and not matched
            and (is_last or (not run_known and run_end_idx == len(groups) - 1))
        ):
            # Hold an unmarked trailing user record or run until its hook or next turn.
            all_ready = False
            break
        visible = (
            not any(_entry_private(e, periods) for e in matched)
            if matched
            else not bool(periods.boundaries)
        )
        turn_stopped = (
            not is_last
            and bool(matched)
            and all(e.stop_ts is not None for e in matched)
        )
        open_trailing = (
            is_last and bool(matched) and any(e.stop_ts is None for e in matched)
        )
        if force or (not is_last and not visible):
            ready = len(turn.records)
        else:
            ready = 0
            for idx, rec in enumerate(turn.records):
                if rec.role == "user":
                    ready = idx + 1
                    continue
                stopped = turn_stopped or (
                    not open_trailing
                    and final
                    and whole
                    and (final_before is None or rec.start < final_before)
                )
                if not is_last or idx < len(turn.records) - 1:
                    if stopped or all(
                        cid in joined for cid in _tool_call_ids(rec.message)
                    ):
                        ready = idx + 1
                        continue
                    break
                if stopped:
                    ready = idx + 1
                break

        if ready > 0:
            if visible:
                cancelled = bool(matched) and _user_cancelled(
                    matched[-1], cancels or {}
                )
                for rec in turn.records[:ready]:
                    if step := _step_from_record(rec, step_id=step_id, results=joined):
                        # Grok writes no mark; only the turn's last record can be cut.
                        last = cancelled and rec is turn.records[-1]
                        if last and _cut_short(rec, joined):
                            mark_aborted(step)
                        steps.append(step)
                        if step_ends is not None:
                            step_ends.append(base_offset + rec.stop)
                        step_id += 1
            consumed = turn.records[ready - 1].stop
        if ready < len(turn.records):
            all_ready = False
            break

    if all_ready and complete_end > consumed:
        consumed = complete_end

    if consumed:
        sl = data[:consumed]
        if (rel := last_grok_user_start(sl)) is not None:
            known["last_user_pos"] = base_offset + rel
        run = last_grok_user_run(sl, base_offset, user_run)
        if run is not None:
            known["user_run"] = list(run)
        else:
            known.pop("user_run", None)

    return SessionPiece(
        steps=steps,
        consumed=consumed,
        next_step_id=step_id,
        total_tokens=None,
        model_name=None,
        agent_version=None,
        interval=None,
        carried=known or None,
    )
