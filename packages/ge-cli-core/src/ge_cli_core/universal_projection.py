"""One projector for every harness log (414): a shape row lifts known events by
path; the heuristic lift reads any JSON or prose line no row names."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from ge_cli_core.codex_projection import (
    COST_TOKEN_FIELDS,
    CostEstimator,
    Projection,
    ProjectionState,
    clean_cost,
    estimate_cost,
    join_loose_parts,
    session_digest,
)

_FALLBACK_RESULT = "[no result recorded in live preview]"
COST_USAGE_KEYS = frozenset(
    (
        *COST_TOKEN_FIELDS,
        "total_tokens",
        "total",
        "totalTokens",
        "input",
        "output",
        "prompt_tokens",
        "completion_tokens",
        "inputTokens",
        "outputTokens",
    )
)
_PRICED_COUNTS = frozenset({"input_tokens", "output_tokens"})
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
        return json.dumps(value, ensure_ascii=False)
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
    call_name_id_separator: str | None = None
    merge_calls_by_id: bool = False
    call_args: str | None = None
    call_update_id: str | None = None
    call_update_name: str | None = None
    call_update_args: str | None = None
    result_id: str | None = None
    result: str | None = None
    result_error: str | None = None  # truthy value marks the result an error
    error: bool = False  # every result from this kind is an error
    model: str | None = None
    model_from_list: bool = False
    version: str | None = None
    usage: str | None = None
    cumulative: str | None = None  # usage keys with this prefix are run totals; dropped
    delta: bool = False  # text and thinking append to the pending turn
    opens: bool = False  # flush the pending turn before applying this event
    opens_after_calls: bool = False  # a new streamed message after a tool turn
    boundary: bool = False  # flush the pending turn after applying this event
    replay: bool = False  # text repeats the last agent message; keep the remainder

    def paths(self) -> list[str]:
        own = [
            self.text,
            self.thinking,
            self.call_update_id,
            self.call_update_name,
            self.call_update_args,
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
    session: str | None = None  # the session ID on a model or usage record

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
    call_update: tuple[str, str | None, Any] | None = None
    merge_calls_by_id: bool = False
    model: str | None = None
    version: str | None = None
    model_session: str | None = None  # named beside the model
    usage: dict[str, Any] | None = None
    usage_session: str | None = None  # named beside the usage
    delta: bool = False
    opens: bool = False
    opens_after_calls: bool = False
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
_SPEECH_KEYS = ("text", "content", "message", "response")
_THINK_KEYS = ("thinking", "reasoning", "think", "reasoningText")
_CALL_NAME_KEYS = ("toolName", "tool_name", "tool", "ToolName", "function_name")
_CALL_ARG_KEYS = ("arguments", "args", "input", "parameters", "Arguments")
_CALL_ID_KEYS = ("toolCallId", "tool_call_id", "callID", "call_id", "tool_use_id", "id")
_RESULT_KEYS = ("result", "output", "return_value", "partialResult", "observation")
_USAGE_KEYS = ("usage", "tokens", "token_usage", "aggregateUsage")
_MODEL_KEYS = ("model", "model_name", "modelName")
# Saved since STA-1951; a checkpoint without them is an earlier release's.
OPTIONAL_STATE_KEYS = frozenset(
    ("committed_session", "replaced_usage", "replaced_session", "session_models")
)
_SESSION_KEYS = ("session_id", "sessionId", "sessionID", "conversation_id")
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
    obj: Any,
    depth: int = 0,
    *,
    skip: tuple[str, ...] = (),
    session: str | None = None,
) -> Iterator[tuple[dict[str, Any], str | None]]:
    """Visit each node with the session it names or its nearest parent names."""
    if isinstance(obj, dict):
        session = _first_str(obj, _SESSION_KEYS) or session
        yield obj, session
        if depth < 5:
            for key, value in obj.items():
                if key not in skip:
                    yield from _walk(value, depth + 1, skip=skip, session=session)
    elif isinstance(obj, list) and depth < 5:
        for value in obj:
            yield from _walk(value, depth + 1, skip=skip, session=session)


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


def _heuristic_text(
    obj: Mapping[str, Any],
    keys: tuple[str, ...] = _TEXT_KEYS,
    skip: tuple[str, ...] = (),
) -> str:
    """The first readable text under *keys*, outermost node first, never a JSON blob."""
    for node, _ in _walk(obj, depth=2, skip=skip):
        for key in keys:
            if key in node and key not in _THINK_KEYS and key != "data":
                text = as_text(node[key])
                if text and not text.startswith("{"):
                    return text
    return ""


def heuristic_lift(obj: Mapping[str, Any]) -> _Event:
    """Read an event of unknown vocabulary by the field names harnesses share."""
    event = _Event()
    kind = _heuristic_kind(obj).lower()
    for node, session in _walk(obj, skip=_PAYLOAD_KEYS):
        role = node.get("role")
        if (
            isinstance(role, str)
            and event.role == "agent"
            and role in ("user", "system")
        ):
            event.role = role
        if event.model is None and (model := _first_str(node, _MODEL_KEYS)):
            event.model, event.model_session = model, session
        if event.usage is None:
            for key in _USAGE_KEYS:
                if isinstance(node.get(key), dict):
                    event.usage, event.usage_session = node[key], session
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
    if not event.results:
        # Beside a call only a message key outside its data holds the agent's words.
        event.text = (
            _heuristic_text(obj, _SPEECH_KEYS, _PAYLOAD_KEYS)
            if event.calls
            else _heuristic_text(obj)
        )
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
        opens_after_calls=rule.opens_after_calls,
        merge_calls_by_id=rule.merge_calls_by_id,
        boundary=rule.boundary,
        replay=rule.replay,
    )
    if shape.session and (rule.model or rule.usage):
        event.model_session = event.usage_session = resolve_path(obj, shape.session)
    if rule.model:
        model = resolve_path(obj, rule.model)
        if rule.model_from_list and isinstance(model, list):
            model = next(
                (value for value in reversed(model) if isinstance(value, str)), None
            )
        event.model = model if isinstance(model, str) and model else None
    if rule.version:
        version = resolve_path(obj, rule.version)
        event.version = version if isinstance(version, str) and version else None
    if rule.usage:
        usage = resolve_path(obj, rule.usage)
        if isinstance(usage, dict) and rule.cumulative is not None:
            usage = {
                k: v for k, v in usage.items() if not k.startswith(rule.cumulative)
            }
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
        call_id = resolve_path(node, rule.call_id) if rule.call_id else None
        if rule.call_name_id_separator and isinstance(call_id, str):
            prefix, separator, _ = call_id.partition(rule.call_name_id_separator)
            if separator and prefix:
                name = prefix
        if not isinstance(name, str) or not name:
            continue
        args = resolve_path(node, rule.call_args) if rule.call_args else None
        event.calls.append(_call(call_id, name, args))
    if rule.call_update_id:
        call_id = resolve_path(obj, rule.call_update_id)
        if isinstance(call_id, str) and call_id:
            name = (
                resolve_path(obj, rule.call_update_name)
                if rule.call_update_name
                else None
            )
            args = (
                resolve_path(obj, rule.call_update_args)
                if rule.call_update_args
                else None
            )
            event.call_update = (call_id, name if isinstance(name, str) else None, args)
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
    """The pending-turn machine every harness log folds through."""

    def __init__(
        self,
        shape: EventShape | None = None,
        *,
        agent_name: str | None = None,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
    ) -> None:
        """Start an empty turn for *shape* (or the heuristic lift); the first step takes
        *next_step_id*."""
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.shape = shape
        self.agent_name = agent_name
        self.next_step_id = next_step_id
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.total_tokens: int | None = None
        self.committed_usage: dict[str, int] | None = None
        self.unemitted_usage: dict[str, int] = {}
        self.committed_model_name: str | None = None
        self.unemitted_model_name: str | None = None
        self.committed_session: str | None = None  # hashed, as named by the usage
        self.unemitted_session: str | None = None
        # Each named session's model; empty when no session named the current one.
        self.session_models: dict[str, str] = {}
        # Undo for an open turn: the model and map before it, and what it changed.
        self.renamed: dict[str, str | None] = {}
        self.cursor_models: tuple[str | None, dict[str, str], dict[str, str | None]] = (
            self.model_name,
            self.session_models,
            self.renamed,
        )
        self.unemitted_split = False  # one turn mixes two sessions' prices
        # A replaced file's complete call, held until a record names its model.
        self.replaced_usage: dict[str, int] | None = None
        self.replaced_session: str | None = None
        self.carried_cost_usd: float | None = None
        self.cost_unknown = False
        self.unemitted_tokens = 0  # counted since the last flush, no step out yet
        self.pending_text: list[str] = []
        self.pending_thinking: list[str] = []
        # A short or whitespace-ended text piece: the text pieces join with no breaks.
        self.text_fragments = False
        self.loose_parts: dict[int, int] = {}  # pieces per list since its last join
        self.has_text: dict[int, bool] = {}  # a list holds non-blank text
        self.pending_calls: list[dict[str, Any]] = []
        self.pending_call_keys: set[tuple[Any, Any]] = set()  # (id, name) of each
        # Review (2026-12-06): index call IDs; no new per-turn refusal (Code 14).
        self.pending_calls_by_id: dict[str, dict[str, Any]] = {}
        self.pending_results: dict[str | None, str] = {}
        self.pending_unanswered_call_ids: set[str] = set()
        self.pending_usage: dict[str, Any] | None = None
        self.pending_delta = False  # text is still arriving piecewise
        self.last_agent_message = ""
        self.prose: list[str] = []
        self.loose_prose = 0  # prose lines since `prose` was last joined
        self.saw_content = False

    @property
    def has_pending(self) -> bool:
        """True while a turn, prose or a usage has no step yet."""
        # Review finding shown invalid: a held usage keeps the cursor and the live total
        # behind it on purpose, as a pending turn does, until its call or the hand-off
        # fold gives it a step; committed_tokens then counts it once after a restart.
        return self.saw_content or bool(self.prose) or self.pending_usage is not None

    @property
    def committed_tokens(self) -> int | None:
        """The run total less the usage whose step is not out, the total a saved cursor
        holds so a restart that replays that usage counts it once."""
        if self.total_tokens is None:
            return None
        return self.total_tokens - self.unemitted_tokens

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_prose(steps)
            self._flush(steps)
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        """Keep the models at the cursor even when the next turn is still pending."""
        self.renamed = {}
        before = (self.model_name, self.session_models, self.renamed)
        was_pending = self.has_pending
        steps = self._project_line(line)
        if steps or not was_pending:
            self.cursor_models = before
        elif self.cursor_models[1] is before[1]:
            for session, model in self.renamed.items():
                self.cursor_models[2].setdefault(session, model)
        return steps

    def _project_line(self, line: str) -> list[dict[str, Any]]:
        """Project JSON events and prose into completed steps."""
        steps: list[dict[str, Any]] = []
        if not line:
            self._flush_prose(steps)
            return steps
        line = _ANSI.sub("", line)
        if "\r" in line:
            line = line.rpartition("\r")[2]  # a progress line: keep its final state
        event = self._parse(line)
        if event is None:
            self._consume_prose(line, steps)
            return steps
        self._flush_prose(steps)
        self._apply(event, steps)
        return steps

    def flush_idle(self) -> list[dict[str, Any]]:
        """At the end of the file, show prose waiting for a break and a whole turn (each
        call answered, no delta in flight); a usage with no content stays pending."""
        steps: list[dict[str, Any]] = []
        self._flush_prose(steps)
        # Review finding shown invalid: this hold serves every row and the heuristic
        # lift. A whole turn shown before the boundary carrying its usage (opencode,
        # antigravity) splits by another path; holding turns or amending published
        # steps would fix it, a choice left to the owner.
        if self.saw_content and not self.pending_delta and self._calls_answered:
            self._flush(steps)
        return steps

    @property
    def _calls_answered(self) -> bool:
        """Use unanswered IDs, retaining the single anonymous result case."""
        if len(self.pending_calls) == 1 and None in self.pending_results:
            return True
        return not self.pending_unanswered_call_ids

    def _models(self) -> dict[str, Any]:
        """Copy the models at the cursor, before any turn still open."""
        if not self.has_pending:
            return dict(
                model_name=self.model_name, session_models=dict(self.session_models)
            )
        model_name, models, renamed = self.cursor_models
        undone = {k: v for k, v in (models | renamed).items() if v is not None}
        return dict(model_name=model_name, session_models=undone)

    def export_state(self) -> dict[str, Any]:
        """Checkpoint only the usage whose records will not replay."""
        return dict(
            total_tokens=self.committed_tokens,
            **self._models(),
            committed_model_name=self.committed_model_name,
            committed_usage=self.committed_usage,
            committed_session=self.committed_session,
            replaced_usage=self.replaced_usage,
            replaced_session=self.replaced_session,
            carried_cost_usd=self.carried_cost_usd,
            cost_unknown=self.cost_unknown,
        )

    def restore_state(self, state: dict[str, Any], *, rotated: bool = False) -> None:
        """Restore the prior price and the last counters still available to price."""
        self.total_tokens = state.get("total_tokens")
        self.model_name = state.get("model_name")
        self.session_models = dict(state.get("session_models") or {})
        self.committed_model_name = state.get("committed_model_name", self.model_name)
        self.carried_cost_usd = state.get(
            "carried_cost_usd", state.get("estimated_cost_usd")
        )
        self.cost_unknown = state.get(
            "cost_unknown", bool(self.total_tokens) and self.carried_cost_usd is None
        )
        self.committed_session = state.get("committed_session")
        self.replaced_session = state.get("replaced_session")
        self.committed_usage = self._stored_counts(state.get("committed_usage"))
        self.replaced_usage = self._stored_counts(state.get("replaced_usage"))
        if rotated and self.committed_usage:
            self._replace_usage(self.committed_usage)

    def _stored_counts(self, usage: dict[str, int] | None) -> dict[str, int] | None:
        """Read back the counts still to price; without an estimator none can be."""
        if not usage:
            return None
        if self._estimate_cost is None:
            self.cost_unknown = True
            return None
        return {k: usage[k] for k in COST_USAGE_KEYS if k in usage}

    def _replace_usage(self, usage: dict[str, int]) -> None:
        """Hold the old file's one complete, named call without a model; seal others."""
        if (
            self.cost_unknown
            or self.replaced_usage
            or self.committed_model_name
            or not self.committed_session
            or not usage.keys() >= _PRICED_COUNTS
        ):
            self._seal_cost(self._committed_cost())
            return
        self.replaced_usage = usage
        self.replaced_session = self.committed_session
        self.committed_usage = None

    def _name_model(self, model: str, session: str | None) -> None:
        """Make a model current for its session, or for all when no session is named."""
        self.model_name = model
        if session is None:
            self.session_models = {}
        else:
            self.renamed[session] = self.session_models.pop(session, None)
            self.session_models[session] = model  # the latest named goes last

    def _session_model(self, session: str | None) -> str | None:
        """The model that prices and labels a call, never another session's."""
        if session and self.session_models:
            return self.session_models.get(session)
        return self.model_name

    def _learn_model(self, model: str, session: str | None) -> None:
        """Give an earlier call its model when one record names it and the session."""
        if session is None:
            return
        if self.replaced_usage and session == self.replaced_session:
            price = estimate_cost(self._estimate_cost, model, dict(self.replaced_usage))
            if price is not None:
                price = clean_cost((self.carried_cost_usd or 0) + price)
            self.carried_cost_usd = price
            self.cost_unknown = self.cost_unknown or price is None
            self.replaced_usage = self.replaced_session = None
        if not self.committed_model_name and session == self.committed_session:
            self.committed_model_name = model
        if not self.unemitted_model_name and session == self.unemitted_session:
            self.unemitted_model_name = model

    def _seal_cost(self, price: float | None) -> None:
        """Carry the cumulative price and retire the counters that produced it."""
        self.carried_cost_usd = price
        self.cost_unknown = self.cost_unknown or price is None
        self.committed_usage = None

    def _committed_cost(self) -> float | None:
        """Add the last committed group to the price carried from earlier groups."""
        if self.cost_unknown:
            return None
        if not self.committed_usage:
            return self.carried_cost_usd
        price = estimate_cost(
            self._estimate_cost, self.committed_model_name, dict(self.committed_usage)
        )
        return (
            None if price is None else clean_cost((self.carried_cost_usd or 0) + price)
        )

    def _commit_usage(self) -> None:
        """Keep partial groups from inheriting previously priced fields."""
        model = self.unemitted_model_name
        # A named session's late model comes only from a record that names both.
        if not model and self.unemitted_session is None:
            model = self.model_name
        same_session = self.unemitted_session == self.committed_session
        self.cost_unknown = self.cost_unknown or self.unemitted_split
        if not self.committed_model_name and self.committed_session is None:
            self.committed_model_name = model
        if self.unemitted_usage:
            if self.committed_usage:
                price = self._committed_cost()
                # Complementary input/output counts can complete a partial group.
                partial = _PRICED_COUNTS.intersection(self.committed_usage)
                if (
                    price is not None
                    or not same_session
                    or model != self.committed_model_name
                    or len(partial) != 1
                    or not _PRICED_COUNTS.intersection(self.unemitted_usage)
                ):
                    self._seal_cost(price)
            merged = dict(self.committed_usage or {})
            for key, value in self.unemitted_usage.items():
                merged[key] = merged.get(key, 0) + value
            self.committed_usage = merged
            self.committed_model_name = model
            self.committed_session = self.unemitted_session
        elif self.unemitted_tokens:
            self.cost_unknown = True
        self.unemitted_usage = {}
        self.unemitted_model_name = None
        self.unemitted_session = None
        self.unemitted_split = False

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        """Price the same committed records as the token total."""
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                **({"name": self.agent_name} if self.agent_name else {}),
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=self.committed_tokens,
            estimated_cost_usd=None if self.replaced_usage else self._committed_cost(),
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
        """Collect a prose line for the next agent step; a blank or decoration line
        ends it."""
        if self.shape is not None and self.shape.prose == "drop":
            return
        text = line.strip()
        if not text or _DECORATION.match(text):
            self._flush_prose(steps)
            return
        self.prose.append(text)
        self.loose_prose = join_loose_parts(self.prose, self.loose_prose + 1, "\n")

    def _flush_prose(self, steps: list[dict[str, Any]]) -> None:
        """Emit the collected prose lines as one agent step, after the pending turn."""
        if not self.prose:
            return
        self._flush(steps)
        self._emit(steps, source="agent", message="\n".join(self.prose))
        self.prose = []
        self.loose_prose = 0

    # -- events -----------------------------------------------------------------

    def _apply(self, event: _Event, steps: list[dict[str, Any]]) -> None:
        """Fold one parsed event into the turn: model, version, usage, text, calls and
        results."""
        if event.model:
            named = session_digest(event.model_session)
            self._name_model(event.model, named)
            self._learn_model(event.model, named)
        if event.version:
            self.agent_version = event.version
        if event.usage is not None:
            if self.pending_usage is not None and not self.saw_content:
                self._flush(steps)  # a usage still waiting with no content is a call
            # A usage on an event that opens a turn counts before that flush, so a saved
            # total would hold it past the cursor; no row has one, and a test says so.
            self._add_usage(event.usage, session_digest(event.usage_session))
        if event.role == "ignore":
            return
        if event.role in ("user", "system"):
            self._flush(steps)
            if event.text and not event.delta:
                self._emit(steps, source=event.role, message=event.text)
            return
        if event.opens or (
            event.opens_after_calls and self.pending_calls and self._calls_answered
        ):
            self._flush(steps)
        for call in event.calls:
            if (
                event.merge_calls_by_id
                and call["tool_call_id"]
                and self._update_call(
                    call["tool_call_id"], None, call["arguments"] or None
                )
            ):
                continue
            key = (call["tool_call_id"], call["function_name"])
            if key not in self.pending_call_keys:
                self.pending_call_keys.add(key)
                self.pending_calls.append(call)
                if call["tool_call_id"] not in self.pending_results:
                    self.pending_unanswered_call_ids.add(call["tool_call_id"])
                if event.merge_calls_by_id and call["tool_call_id"]:
                    self.pending_calls_by_id[call["tool_call_id"]] = call
                self.saw_content = True
        if event.call_update is not None and not self._update_call(*event.call_update):
            return
        for call_id, content in event.results:
            self.pending_results[call_id] = content
            if call_id is not None:
                self.pending_unanswered_call_ids.discard(call_id)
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

    def _update_call(self, call_id: str, name: str | None, args: Any) -> bool:
        """Enrich a pending call from a later event without emitting a second call."""
        call = self.pending_calls_by_id.get(call_id)
        if call is None:
            return False
        self.pending_call_keys.discard((call_id, call["function_name"]))
        if name:
            call["function_name"] = name
        if args is not None:
            call["arguments"] = _call(call_id, call["function_name"], args)["arguments"]
        self.pending_call_keys.add((call_id, call["function_name"]))
        return True

    def _append(self, parts: list[str], text: str, delta: bool) -> None:
        """Add a delta or whole block to *parts*; a whole block replaces pieces that
        held only blank text."""
        if not delta and parts and parts[-1] == text:
            return  # the same block reported twice (message_end after message_start)
        if delta:
            self.pending_delta = True
            parts.append(text)
        elif self.has_text.get(id(parts), False):
            parts.append(text)
        else:
            parts[:] = [text]
            self.loose_parts[id(parts)] = 0
            self.has_text[id(parts)] = False
            self.text_fragments = self.text_fragments and parts is not self.pending_text
        if text.strip():
            self.has_text[id(parts)] = True
        if parts is self.pending_text and (text.endswith((" ", "\n")) or len(text) < 4):
            self.text_fragments = True
        # Paragraph pieces stay apart until a fragment shows they join without breaks:
        # joining earlier would fix the separator before the turn knows it, and a whole
        # block's ~49-byte string overhead is small beside its text (8-character deltas,
        # the measured case, are joined above).
        if parts is self.pending_thinking or self.text_fragments:
            self.loose_parts[id(parts)] = join_loose_parts(
                parts, self.loose_parts.get(id(parts), 0) + 1
            )
        self.saw_content = True

    def _add_usage(self, usage: dict[str, Any], session: str | None) -> None:
        """Keep an event's usage for its step and add its numeric fields to the run's
        totals."""
        model = self._session_model(session)
        # Two sessions in one turn price together only when complete on one model.
        mixed = bool(self.unemitted_usage) and session != self.unemitted_session
        if mixed and not (
            usage.keys() & self.unemitted_usage.keys() >= _PRICED_COUNTS
            and model
            and model == self.unemitted_model_name
        ):
            self.unemitted_split = True
        self.unemitted_session = None if mixed else session
        self.pending_usage = usage
        total = self.total_usage or {}
        # Keep the full diagnostic totals separate from the fixed pricing fields.
        if self.unemitted_model_name or not (session and self.unemitted_usage):
            self.unemitted_model_name = model
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            total[key] = total.get(key, 0) + value
            if (
                self._estimate_cost is not None
                and key in COST_USAGE_KEYS
                and isinstance(value, int)
            ):
                self.unemitted_usage[key] = self.unemitted_usage.get(key, 0) + value
        self.total_usage = total
        counted = _usage_total(usage)
        if counted is not None:
            self.total_tokens = (self.total_tokens or 0) + counted
            self.unemitted_tokens += counted

    def _flush(self, steps: list[dict[str, Any]]) -> None:
        """Emit the pending turn as one agent step with its calls, results and usage; a
        usage with no content gets a step of its own. Then reset."""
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
                if self.text_fragments
                else "\n\n".join(p.strip() for p in self.pending_text if p.strip()),
                reasoning="".join(self.pending_thinking).strip() or None,
                tool_calls=list(self.pending_calls) or None,
                observation=observations,
                metrics=_metrics(self.pending_usage),
            )
        elif (metrics := _metrics(self.pending_usage)) is not None:
            # Review finding shown invalid: the viewer builds rows from message,
            # reasoning and calls and skips a step with none when it picks the final
            # row, so this step adds no row; it counts as a turn by design, and stored
            # traces keep their sums until they are re-extracted.
            said = self.last_agent_message
            self._emit(steps, source="agent", message="", metrics=metrics)
            self.last_agent_message = said  # a replay trims against what was said
        self.pending_text = []
        self.pending_thinking = []
        self.text_fragments = False
        self.loose_parts = {}
        self.has_text = {}
        self.pending_calls = []
        self.pending_call_keys = set()
        self.pending_calls_by_id = {}
        self.pending_results = {}
        self.pending_unanswered_call_ids = set()
        self._commit_usage()
        self.pending_usage = None
        self.unemitted_tokens = 0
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
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": None,
            "source": source,
            "message": message,
        }
        if source == "agent" and (tool_calls or reasoning or metrics):
            step["llm_call_count"] = 1
        model = self._session_model(self.unemitted_session)
        if self.session_models and self.unemitted_usage:  # the model that priced it
            model = None if self.unemitted_split else self.unemitted_model_name
        if source == "agent" and model:
            step["model_name"] = model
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


#: Words a usage key uses for tokens the model spent reasoning: `thinking_tokens` (agy),
#: `reasoning` (pi, OpenCode), `thoughts` (the Gemini CLI records Harbor reads).
_REASONING_WORDS = ("reason", "think", "thought")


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
    """One step's ATIF metrics from a native usage object; reasoning goes in `extra`."""
    if not usage:
        return None
    metrics: dict[str, Any] = {}
    for key, value in usage.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        lower = key.lower()
        if "cache" in lower and ("write" in lower or "creat" in lower):
            # A cache write is input billed at its own rate, never a cache read.
            extra = metrics.setdefault("extra", {})
            extra["cache_write_input_tokens"] = (
                extra.get("cache_write_input_tokens", 0) + value
            )
            metrics["prompt_tokens"] = metrics.get("prompt_tokens", 0) + value
        elif "cache" in lower:
            # Cached input is input: counted in the prompt and named apart,
            # as the claude-code projector does.
            metrics["cached_tokens"] = metrics.get("cached_tokens", 0) + value
            metrics["prompt_tokens"] = metrics.get("prompt_tokens", 0) + value
        elif "input" in lower or "prompt" in lower:
            metrics["prompt_tokens"] = metrics.get("prompt_tokens", 0) + value
        elif "output" in lower or "completion" in lower:
            metrics["completion_tokens"] = metrics.get("completion_tokens", 0) + value
        elif any(word in lower for word in _REASONING_WORDS):
            # A reasoning count no branch above took (its name holds no input, output or
            # cache word) sits beside the completion and never adds to it.
            extra = metrics.setdefault("extra", {})
            extra["reasoning_tokens"] = extra.get("reasoning_tokens", 0) + value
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
    ) -> UniversalProjector:
        return UniversalProjector(
            shape,
            agent_name=agent_name,
            next_step_id=next_step_id,
            estimate_cost=estimate_cost,
        )

    return factory
