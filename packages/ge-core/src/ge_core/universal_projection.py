"""One projector for every harness log (414): a shape row lifts known events by
path; the heuristic lift reads any JSON or prose line no row names."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from ge_core.codex_projection import (
    MAX_NATIVE_LINE_BYTES,
    MAX_PENDING_MESSAGE_BYTES,
    MAX_PREVIEW_STEPS,
    MAX_SUPPORTED_OVERSIZED_LINE_BYTES,
    CostEstimator,
    Projection,
    ProjectionState,
    TailLimitError,
    omitted_note,
)

MAX_PARAGRAPH_CHARS = 4_096
MAX_RESULT_CHARS = 16 * 1024
MAX_PENDING_CALLS = 256
MAX_USAGE_KEYS = 64
_FALLBACK_RESULT = "[no result recorded in live preview]"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DECORATION = re.compile(r"^[\s│┃|─━┌┐└┘├┤┬┴┼╭╮╰╯═╔╗╚╝╠╣╦╩╬+\-=*#~_.·…]*$")
_SEGMENT = re.compile(r"^([^\[\]]*)(?:\[([^\]]*)\])?$")


# --- path language -----------------------------------------------------------


def resolve_path(obj: Any, path: str) -> Any:
    """`a.b[type=text].c`: keys by name, `[]` fans over a list, `[k=v]` filters.
    `a|b` tries alternatives in order. None when nothing resolves."""
    for alternative in path.split("|"):
        value = _resolve_one(obj, alternative)
        if value is not None:
            return value
    return None


def _resolve_one(obj: Any, path: str) -> Any:
    current: list[Any] = [obj]
    fanned = False
    for segment in path.split("."):
        match = _SEGMENT.match(segment)
        if match is None:
            return None
        name, condition = match.group(1), match.group(2)
        following: list[Any] = []
        for node in current:
            if name:
                if not isinstance(node, dict) or node.get(name) is None:
                    continue
                node = node[name]
            if condition is None:
                following.append(node)
                continue
            fanned = True
            if not isinstance(node, list):
                continue
            key, _, wanted = condition.partition("=")
            for item in node:
                if not condition or (
                    isinstance(item, dict) and str(item.get(key)) == wanted
                ):
                    following.append(item)
        current = following
        if not current:
            return None
    return current if fanned else current[0]


def as_text(value: Any, depth: int = 0) -> str:
    """Text a viewer would read: strings as-is, lists joined, dicts by text key."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "\n".join(
            part for part in (as_text(v, depth + 1) for v in value) if part
        )
    if isinstance(value, dict) and depth < 4:
        for key in _TEXT_KEYS:
            if key in value:
                text = as_text(value[key], depth + 1)
                if text:
                    return text
        return json.dumps(value, ensure_ascii=False)[:MAX_RESULT_CHARS]
    return ""


# --- shape rows ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EventRule:
    """What one event kind contributes to the pending turn; every field a path."""

    role: str = "agent"  # agent | user | system | ignore
    text: str | None = None
    thinking: str | None = None
    calls: str | None = None  # a list of call objects; call_* then resolve per item
    call_id: str | None = None
    call_name: str | None = None
    call_args: str | None = None
    result_id: str | None = None
    result: str | None = None
    result_error: str | None = None  # truthy value marks the result an error
    error: bool = False  # every result from this kind is an error
    model: str | None = None
    version: str | None = None
    usage: str | None = None
    delta: bool = False  # text and thinking append to the pending turn
    opens: bool = False  # flush the pending turn before applying this event
    boundary: bool = False  # flush the pending turn after applying this event
    replay: bool = False  # text repeats the last agent message; keep the remainder

    def paths(self) -> list[str]:
        own = [
            self.text,
            self.thinking,
            self.result_id,
            self.result,
            self.result_error,
            self.model,
            self.version,
            self.usage,
        ]
        if self.calls is None:
            own += [self.call_id, self.call_name, self.call_args]
        else:
            own.append(self.calls)
            own += [
                f"{self.calls}.{p}"
                for p in (self.call_id, self.call_name, self.call_args)
                if p
            ]
        return [p for p in own if p]


@dataclass(frozen=True, slots=True)
class EventShape:
    """A harness's JSON vocabulary: the kind paths and one rule per kind."""

    kind: tuple[str, ...]
    rules: Mapping[str, EventRule]
    prose: str = "step"  # step | drop: what a non-JSON line becomes

    def kind_of(self, event: Mapping[str, Any]) -> str:
        parts = []
        for path in self.kind:
            value = resolve_path(event, path)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                parts.append(str(value))
        return ".".join(parts)


@dataclass(slots=True)
class _Event:
    role: str = "agent"
    text: str = ""
    thinking: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)
    results: list[tuple[str | None, str]] = field(default_factory=list)
    model: str | None = None
    version: str | None = None
    usage: dict[str, Any] | None = None
    delta: bool = False
    opens: bool = False
    boundary: bool = False
    replay: bool = False


_TEXT_KEYS = (
    "text",
    "content",
    "message",
    "response",
    "output",
    "result",
    "think",
    "thinking",
    "reasoning",
    "summary",
    "user_input",
    "data",
    "delta",
    "deltaContent",
    "chunk",
)
_THINK_KEYS = ("thinking", "reasoning", "think", "reasoningText")
_CALL_NAME_KEYS = ("toolName", "tool_name", "tool", "ToolName", "function_name")
_CALL_ARG_KEYS = ("arguments", "args", "input", "parameters", "Arguments")
_CALL_ID_KEYS = ("toolCallId", "tool_call_id", "callID", "call_id", "tool_use_id", "id")
_RESULT_KEYS = ("result", "output", "return_value", "partialResult", "observation")
_USAGE_KEYS = ("usage", "tokens", "token_usage", "aggregateUsage")
_MODEL_KEYS = ("model", "model_name", "modelName")
_KIND_KEYS = ("type", "event", "method", "kind", "subtype")
_NEST_KEYS = ("event", "params", "payload", "step_update", "part", "data", "item")
_PAYLOAD_KEYS = (*_CALL_ARG_KEYS, *_RESULT_KEYS)  # tool data, never the turn's shape
_END_WORDS = (
    "end",
    "finish",
    "complete",
    "completed",
    "done",
    "result",
    "stop",
    "settled",
)
_DELTA_WORDS = ("delta", "part", "update", "chunk", "start", "begin")
_CALL_EXCLUDE_WORDS = ("result", "end", "complete", "response")


def _walk(
    obj: Any, depth: int = 0, *, skip: tuple[str, ...] = ()
) -> Iterator[dict[str, Any]]:
    if isinstance(obj, dict):
        yield obj
        if depth < 5:
            for key, value in obj.items():
                if key not in skip:
                    yield from _walk(value, depth + 1, skip=skip)
    elif isinstance(obj, list) and depth < 5:
        for value in obj:
            yield from _walk(value, depth + 1, skip=skip)


def _first_str(node: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = node.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _heuristic_kind(obj: Mapping[str, Any]) -> str:
    parts = [v for k in _KIND_KEYS if isinstance(v := obj.get(k), str)]
    for nest in ("event", "params", "step_update", "part"):
        nested = obj.get(nest)
        if isinstance(nested, dict):
            parts += [
                v
                for k in ("type", "step_type", "state")
                if isinstance(v := nested.get(k), str)
            ]
    return ".".join(parts)


def _heuristic_text(obj: Mapping[str, Any]) -> str:
    """The first readable text key, outermost node first, never a JSON blob."""
    for node in _walk(obj, depth=2):
        for key in _TEXT_KEYS:
            if key in node and key not in _THINK_KEYS and key != "data":
                text = as_text(node[key])
                if text and not text.startswith("{"):
                    return text
    return ""


def heuristic_lift(obj: Mapping[str, Any]) -> _Event:
    """Read an event of unknown vocabulary by the field names harnesses share."""
    event = _Event()
    kind = _heuristic_kind(obj).lower()
    for node in _walk(obj, skip=_PAYLOAD_KEYS):
        role = node.get("role")
        if (
            isinstance(role, str)
            and event.role == "agent"
            and role in ("user", "system")
        ):
            event.role = role
        if event.model is None:
            event.model = _first_str(node, _MODEL_KEYS)
        if event.usage is None:
            for key in _USAGE_KEYS:
                if isinstance(node.get(key), dict):
                    event.usage = node[key]
                    break
        name = _first_str(node, _CALL_NAME_KEYS)
        args: Any = None
        function = node.get("function")
        if name is None and isinstance(function, dict):
            name = _first_str(function, ("name",))
            args = function.get("arguments")
        else:
            args = next((node[k] for k in _CALL_ARG_KEYS if k in node), None)
        call_id = _first_str(node, _CALL_ID_KEYS)
        if (
            name
            and args is not None
            and not any(w in kind for w in _CALL_EXCLUDE_WORDS)
        ):
            event.calls.append(_call(call_id, name, args))
        result = next((node[k] for k in _RESULT_KEYS if k in node), None)
        if (
            result is not None
            and (call_id or "tool" in kind)
            and any(w in kind for w in ("result", "end", "complete", "done", "tool"))
        ):
            error = bool(node.get("isError") or node.get("is_error"))
            event.results.append((call_id, _result_text(result, error)))
        if not event.thinking:
            thought = _first_str(node, _THINK_KEYS)
            if thought is None and node.get("type") in (
                "thinking",
                "reasoning",
                "think",
            ):
                thought = as_text(node)
            event.thinking = thought or ""
    if not event.calls and not event.results:
        event.text = _heuristic_text(obj)
    event.boundary = any(
        kind.endswith(w) or f".{w}" in kind or f"_{w}" in kind for w in _END_WORDS
    )
    event.delta = any(w in kind for w in _DELTA_WORDS) and not event.boundary
    return event


def _call(call_id: Any, name: str, args: Any) -> dict[str, Any]:
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except ValueError:
            parsed = {"raw": args}
        args = parsed if isinstance(parsed, dict) else {"raw": args}
    if not isinstance(args, dict):
        args = {"value": args} if args is not None else {}
    return {
        "tool_call_id": str(call_id) if call_id is not None else "",
        "function_name": name,
        "arguments": args,
    }


def _result_text(value: Any, error: bool) -> str:
    text = as_text(value)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + omitted_note("Tool result tail", len(text))
    if error:
        return f"[error] {text}" if text else "[error]"
    return text


def shaped_lift(shape: EventShape, obj: Mapping[str, Any]) -> _Event | None:
    """Read an event by its row; None when the row names no such kind."""
    rule = shape.rules.get(shape.kind_of(obj))
    if rule is None:
        return None
    event = _Event(
        role=rule.role,
        delta=rule.delta,
        opens=rule.opens,
        boundary=rule.boundary,
        replay=rule.replay,
    )
    if rule.model:
        model = resolve_path(obj, rule.model)
        event.model = model if isinstance(model, str) and model else None
    if rule.version:
        version = resolve_path(obj, rule.version)
        event.version = version if isinstance(version, str) and version else None
    if rule.usage:
        usage = resolve_path(obj, rule.usage)
        event.usage = usage if isinstance(usage, dict) else None
    if rule.role == "ignore":
        return event
    if rule.text:
        event.text = as_text(resolve_path(obj, rule.text))
    if rule.thinking:
        event.thinking = as_text(resolve_path(obj, rule.thinking))
    call_nodes: list[Any]
    if rule.calls:
        found = resolve_path(obj, rule.calls)
        call_nodes = found if isinstance(found, list) else []
    else:
        call_nodes = [obj] if rule.call_name else []
    for node in call_nodes:
        name = resolve_path(node, rule.call_name) if rule.call_name else None
        if not isinstance(name, str) or not name:
            continue
        call_id = resolve_path(node, rule.call_id) if rule.call_id else None
        args = resolve_path(node, rule.call_args) if rule.call_args else None
        event.calls.append(_call(call_id, name, args))
    if rule.result:
        result = resolve_path(obj, rule.result)
        if result is not None:
            call_id = resolve_path(obj, rule.result_id) if rule.result_id else None
            error = rule.error or bool(
                rule.result_error and resolve_path(obj, rule.result_error)
            )
            event.results.append(
                (
                    str(call_id) if call_id is not None else None,
                    _result_text(result, error),
                )
            )
    return event


# --- the projector --------------------------------------------------------------


class UniversalProjector:
    """The bounded pending-turn machine every harness log folds through."""

    def __init__(
        self,
        shape: EventShape | None = None,
        *,
        agent_name: str | None = None,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
        native_line_limit: int | None = None,
    ) -> None:
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.shape = shape
        self.agent_name = agent_name
        self.next_step_id = next_step_id
        self._estimate_cost = estimate_cost
        self._native_line_limit = (
            MAX_NATIVE_LINE_BYTES if native_line_limit is None else native_line_limit
        )
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.total_tokens: int | None = None
        self.pending_text: list[str] = []
        self.pending_thinking: list[str] = []
        self.pending_calls: list[dict[str, Any]] = []
        self.pending_results: dict[str | None, str] = {}
        self.pending_bytes = 0
        self.pending_usage: dict[str, Any] | None = None
        self.pending_delta = False  # text is still arriving piecewise
        self.last_agent_message = ""
        self.prose: list[str] = []
        self.prose_chars = 0
        self.saw_content = False

    @property
    def has_pending(self) -> bool:
        return self.saw_content or bool(self.prose)

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_prose(steps)
            self._flush(steps)
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if not line:
            self._flush_prose(steps)
            return steps
        line_bytes = len(line.encode())
        if (
            line_bytes > self._native_line_limit
            and line_bytes > MAX_SUPPORTED_OVERSIZED_LINE_BYTES
        ):
            raise TailLimitError("native log line limit exceeded")
        line = _ANSI.sub("", line)
        if "\r" in line:
            line = line.split("\r")[-1]  # a progress line: keep its final state
        event = self._parse(line)
        if event is None:
            self._consume_prose(line, steps)
            return steps
        self._flush_prose(steps)
        self._apply(event, steps)
        if self.next_step_id - 1 > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        return steps

    def flush_idle(self) -> list[dict[str, Any]]:
        """The tail reached the end of the file: show prose waiting for a break,
        and a turn that is whole (every call answered, no delta in flight)."""
        steps: list[dict[str, Any]] = []
        self._flush_prose(steps)
        if self.saw_content and not self.pending_delta and self._calls_answered:
            self._flush(steps)
        return steps

    @property
    def _calls_answered(self) -> bool:
        if len(self.pending_calls) == 1 and None in self.pending_results:
            return True
        return all(
            c["tool_call_id"] in self.pending_results for c in self.pending_calls
        )

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        cost = None
        if self._estimate_cost is not None and self.total_usage is not None:
            cost = self._estimate_cost(self.model_name, dict(self.total_usage))
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                **({"name": self.agent_name} if self.agent_name else {}),
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=self.total_tokens,
            estimated_cost_usd=cost,
        )

    # -- lines ------------------------------------------------------------------

    def _parse(self, line: str) -> _Event | None:
        stripped = line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            return None
        try:
            obj = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        if self.shape is not None:
            # A row is authoritative: a kind it does not name is not a step.
            return shaped_lift(self.shape, obj) or _Event(role="ignore")
        return heuristic_lift(obj)

    def _consume_prose(self, line: str, steps: list[dict[str, Any]]) -> None:
        if self.shape is not None and self.shape.prose == "drop":
            return
        text = line.strip()
        if not text or _DECORATION.match(text):
            self._flush_prose(steps)
            return
        separator = 1 if self.prose else 0
        room = MAX_PARAGRAPH_CHARS - self.prose_chars - separator
        if room <= 0:
            self._flush_prose(steps)  # the paragraph is full; this line opens the next
            separator, room = 0, MAX_PARAGRAPH_CHARS
        if len(text) > room:
            self.prose.append(text[:room] + omitted_note("Output", len(text)))
            self.prose_chars = MAX_PARAGRAPH_CHARS
            self._flush_prose(steps)
            return
        self.prose.append(text)
        self.prose_chars += len(text) + separator

    def _flush_prose(self, steps: list[dict[str, Any]]) -> None:
        if not self.prose:
            return
        self._flush(steps)
        self._emit(steps, source="agent", message="\n".join(self.prose))
        self.prose = []
        self.prose_chars = 0

    # -- events -----------------------------------------------------------------

    def _apply(self, event: _Event, steps: list[dict[str, Any]]) -> None:
        if event.model:
            self.model_name = event.model
        if event.version:
            self.agent_version = event.version
        if event.usage is not None:
            self._add_usage(event.usage)
        if event.role == "ignore":
            return
        if event.role in ("user", "system"):
            self._flush(steps)
            if event.text and not event.delta:
                self._emit(steps, source=event.role, message=event.text)
            return
        if event.opens:
            self._flush(steps)
        for call in event.calls:
            if not any(
                c["tool_call_id"] == call["tool_call_id"]
                and c["function_name"] == call["function_name"]
                for c in self.pending_calls
            ):
                if len(self.pending_calls) >= MAX_PENDING_CALLS:
                    raise TailLimitError("native pending tool call limit exceeded")
                self._charge(len(json.dumps(call).encode()))
                self.pending_calls.append(call)
                self.saw_content = True
        for call_id, content in event.results:
            self._charge(len(content.encode()))
            self.pending_results[call_id] = content
            self.saw_content = True
        if event.thinking:
            self._append(self.pending_thinking, event.thinking, event.delta)
        text = event.text
        if event.replay and text and self.last_agent_message:
            # antigravity's `result.response` repeats the streamed deltas.
            whole = text.lstrip()
            if whole.startswith(self.last_agent_message):
                text = whole[len(self.last_agent_message) :]
        if text and not event.results:
            self._append(self.pending_text, text, event.delta)
        if event.boundary:
            self._flush(steps)

    def _append(self, parts: list[str], text: str, delta: bool) -> None:
        if not delta and parts and parts[-1] == text:
            return  # the same block reported twice (message_end after message_start)
        self._charge(len(text.encode()))
        if delta:
            self.pending_delta = True
            parts.append(text)
        else:
            parts[:] = [*parts, text] if parts and "".join(parts).strip() else [text]
        self.saw_content = True

    def _charge(self, count: int) -> None:
        self.pending_bytes += count
        if self.pending_bytes > MAX_PENDING_MESSAGE_BYTES:
            raise TailLimitError("native pending message limit exceeded")

    def _add_usage(self, usage: dict[str, Any]) -> None:
        self._charge(len(json.dumps(usage, default=str).encode()))
        self.pending_usage = usage
        total = self.total_usage or {}
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            total[key] = total.get(key, 0) + value
        if len(total) > MAX_USAGE_KEYS:
            raise TailLimitError("native usage key limit exceeded")
        self.total_usage = total
        counted = _usage_total(usage)
        if counted is not None:
            self.total_tokens = (self.total_tokens or 0) + counted

    def _flush(self, steps: list[dict[str, Any]]) -> None:
        if self.saw_content:
            observations = None
            if self.pending_calls:
                lone = (
                    self.pending_results.get(None)
                    if len(self.pending_calls) == 1
                    else None
                )
                observations = {
                    "results": [
                        {
                            "source_call_id": call["tool_call_id"],
                            "content": self.pending_results.get(call["tool_call_id"])
                            or lone
                            or _FALLBACK_RESULT,
                        }
                        for call in self.pending_calls
                    ]
                }
            self._emit(
                steps,
                source="agent",
                message="".join(self.pending_text).strip()
                if any(p.endswith((" ", "\n")) or len(p) < 4 for p in self.pending_text)
                else "\n\n".join(p.strip() for p in self.pending_text if p.strip()),
                reasoning="".join(self.pending_thinking).strip() or None,
                tool_calls=list(self.pending_calls) or None,
                observation=observations,
                metrics=_metrics(self.pending_usage),
            )
        self.pending_text = []
        self.pending_thinking = []
        self.pending_calls = []
        self.pending_results = {}
        self.pending_bytes = 0
        self.pending_usage = None
        self.pending_delta = False
        self.saw_content = False

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        source: str,
        message: str,
        reasoning: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        observation: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        if self.next_step_id > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": None,
            "source": source,
            "message": message,
        }
        if source == "agent" and (tool_calls or reasoning or metrics):
            step["llm_call_count"] = 1
        if source == "agent" and self.model_name:
            step["model_name"] = self.model_name
        if reasoning:
            step["reasoning_content"] = reasoning
        if tool_calls:
            step["tool_calls"] = tool_calls
        if observation is not None:
            step["observation"] = observation
        if metrics is not None:
            step["metrics"] = metrics
        steps.append(step)
        self.next_step_id += 1
        if source == "agent":
            self.last_agent_message = message


def _usage_total(usage: Mapping[str, Any]) -> int | None:
    for key in ("total", "total_tokens", "totalTokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    counted = [
        value
        for key, value in usage.items()
        if isinstance(value, int)
        and not isinstance(value, bool)
        and any(
            w in key.lower()
            for w in ("input", "prompt", "output", "completion", "cache")
        )
        and not key.lower().startswith("total")
    ]
    return sum(counted) if counted else None


def _metrics(usage: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not usage:
        return None
    metrics: dict[str, Any] = {}
    for key, value in usage.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        lower = key.lower()
        if "cache" in lower:
            # Cached input is input: counted in the prompt and named apart,
            # as the claude-code projector does.
            metrics["cached_tokens"] = metrics.get("cached_tokens", 0) + value
            metrics["prompt_tokens"] = metrics.get("prompt_tokens", 0) + value
        elif "input" in lower or "prompt" in lower:
            metrics["prompt_tokens"] = metrics.get("prompt_tokens", 0) + value
        elif "output" in lower or "completion" in lower:
            metrics["completion_tokens"] = metrics.get("completion_tokens", 0) + value
    total = _usage_total(usage)
    if total is not None:
        metrics["total_tokens"] = total
    return metrics or None


def shaped(shape: EventShape | None, agent_name: str | None = None):
    """A registry factory for `UniversalProjector` bound to one shape row."""

    def factory(
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
        native_line_limit: int | None = None,
    ) -> UniversalProjector:
        return UniversalProjector(
            shape,
            agent_name=agent_name,
            next_step_id=next_step_id,
            estimate_cost=estimate_cost,
            native_line_limit=native_line_limit,
        )

    return factory
