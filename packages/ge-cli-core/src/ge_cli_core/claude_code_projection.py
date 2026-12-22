"""Claude Code stream-json and session files to live-ATIF steps (414, STA-1137)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from ge_cli_core.codex_projection import (
    CostEstimator,
    Projection,
    ProjectionState,
    join_loose_parts,
)

logger = logging.getLogger(__name__)

_FALLBACK_RESULT = "[no output recorded]"
#: Marks a placeholder result for a call whose tool_result never arrived.
MISSING_RESULT_KEY = "tool_result_missing"
_ERROR_NOTE = "[error] tool reported failure"
#: `tool_use_result` keys Harbor folds into the result text; the rest is metadata.
_STREAM_KEYS = ("stdout", "stderr", "exitCode", "exit_code", "interrupted")
#: Stop reasons a message ends on; a `tool_use` turn still waits for its results.
_FINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "max_tokens", "refusal"})


class ClaudeCodeProjector:
    """Project the ATIF preview subset from a claude-code stream-json transcript."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalClaudeCodeProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class IncrementalClaudeCodeProjector:
    """Fold `claude --output-format=stream-json` lines into ATIF steps: one
    assistant `message.id` is one step, as Harbor's session converter does."""

    def __init__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
    ) -> None:
        """Start an empty turn whose first step takes *next_step_id*."""
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.next_step_id = next_step_id
        # Review finding shown invalid: the factory protocol passes *estimate_cost*, and
        # the cost shown is the CLI's own; the live estimator reads Codex's cache keys,
        # so it would leave Claude's cache tokens out.
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.total_cost_usd: float | None = None
        self.pending_id: str | None = None
        self.pending_model: str | None = None
        self.pending_thinking: list[str] = []
        self.pending_text: list[str] = []
        self.loose_parts: dict[int, int] = {}  # blocks per list since its last join
        self.pending_usage: dict[str, Any] | None = None
        self.pending_tool_calls: list[dict[str, Any]] = []
        self.pending_call_ids: set[str] = set()  # each pending call's id
        self.pending_tool_results: dict[str, str] = {}
        self.pending_tool_errors: dict[str, bool] = {}  # each result's own is_error
        self.saw_content = False

    @property
    def has_pending(self) -> bool:
        return self.saw_content

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_pending(steps)
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if not line:
            return steps
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # Review finding shown invalid: claude-code.txt also takes the CLI's stderr,
            # so plain text is expected and raising for *strict* would end the view.
            return steps
        if not isinstance(event, dict):
            return steps
        self._consume_event(event, steps)
        return steps

    def _consume_event(
        self, event: dict[str, Any], steps: list[dict[str, Any]]
    ) -> None:
        """Fold one parsed event, appending the steps it completes."""
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self._consume_init(event)
        elif kind == "assistant":
            message = event.get("message")
            if isinstance(message, dict):
                self._consume_assistant(message, steps)
        elif kind == "user":
            message = event.get("message")
            if isinstance(message, dict):
                self._consume_user(event, message, steps)
        elif kind == "result":
            self._flush_pending(steps)
            self._consume_result(event)

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "claude-code",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=_total_tokens(self.total_usage),
            estimated_cost_usd=self.total_cost_usd,
        )

    def _consume_init(self, event: dict[str, Any]) -> None:
        model = event.get("model")
        if isinstance(model, str) and model:
            self.model_name = model
        version = event.get("claude_code_version")
        if isinstance(version, str) and version:
            self.agent_version = version

    def _consume_assistant(
        self, message: dict[str, Any], steps: list[dict[str, Any]]
    ) -> None:
        msg_id = message.get("id")
        content = message.get("content")
        if not isinstance(msg_id, str) or not isinstance(content, list):
            return
        if self.pending_id is not None and self.pending_id != msg_id:
            self._flush_pending(steps)
        self.pending_id = msg_id
        model = message.get("model")
        if isinstance(model, str) and model:
            self.pending_model = model
            self.model_name = self.model_name or model
        usage = message.get("usage")
        if isinstance(usage, dict):
            self.pending_usage = usage  # streaming rewrites usage; the last wins
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "thinking":
                self._append_pending(self.pending_thinking, block.get("thinking"))
            elif block_type == "text":
                self._append_pending(self.pending_text, block.get("text"))
            elif block_type == "tool_use":
                self._consume_tool_use(block)

    def _consume_tool_use(self, block: dict[str, Any]) -> None:
        """Hold a tool_use block as a pending call, indexed by its id."""
        call_id = block.get("id")
        name = block.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str):
            return
        arguments = block.get("input")
        if not isinstance(arguments, dict):
            arguments = {}
        call = {"tool_call_id": call_id, "function_name": name, "arguments": arguments}
        self.pending_tool_calls.append(call)
        self.pending_call_ids.add(call_id)
        self.saw_content = True

    def _consume_user(
        self,
        event: dict[str, Any],
        message: dict[str, Any],
        steps: list[dict[str, Any]],
    ) -> None:
        content = message.get("content")
        if isinstance(content, str):
            self._emit_user(event, content, steps)
            return
        if not isinstance(content, list):
            return
        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                self._consume_tool_result(block, event.get("tool_use_result"))
            elif block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
        if texts:
            self._emit_user(event, "\n\n".join(texts), steps)

    def _emit_user(
        self, event: dict[str, Any], text: str, steps: list[dict[str, Any]]
    ) -> None:
        self._flush_pending(steps)
        timestamp = event.get("timestamp")
        self._emit(
            steps,
            source="user",
            timestamp=timestamp if isinstance(timestamp, str) else None,
            message=text,
        )

    def _consume_tool_result(self, block: dict[str, Any], native: Any) -> None:
        """Keep a tool_result's text for its pending call; one for no pending call is
        dropped."""
        call_id = block.get("tool_use_id")
        if not isinstance(call_id, str):
            return
        if call_id not in self.pending_call_ids:
            return  # a result for no pending call is never retained
        self.pending_tool_results[call_id] = _tool_result_text(block, native)
        if isinstance(block.get("is_error"), bool):
            self.pending_tool_errors[call_id] = block["is_error"]

    def _result_extra(self, call_id: str) -> dict[str, Any]:
        """Harbor's error flag for a received result; a placeholder is marked."""
        if call_id not in self.pending_tool_results:
            return {"extra": {MISSING_RESULT_KEY: True}}
        flag = self.pending_tool_errors.get(call_id)
        return {} if flag is None else {"extra": {"tool_result_is_error": flag}}

    def _consume_result(self, event: dict[str, Any]) -> None:
        usage = event.get("usage")
        if isinstance(usage, dict):
            self.total_usage = usage
        cost = event.get("total_cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            self.total_cost_usd = float(cost)

    def _append_pending(self, parts: list[str], value: Any) -> None:
        """Add one non-empty block to *parts*, joining batches with a blank line."""
        if not isinstance(value, str) or not value:
            return
        parts.append(value)
        # Blocks render joined by a blank line, so a batch keeps that separator.
        self.loose_parts[id(parts)] = join_loose_parts(
            parts, self.loose_parts.get(id(parts), 0) + 1, "\n\n"
        )
        self.saw_content = True

    def _flush_pending(self, steps: list[dict[str, Any]]) -> None:
        """Emit the pending turn as one agent step with its calls and results, then
        reset."""
        if self.saw_content:
            observations = [
                {
                    "source_call_id": call["tool_call_id"],
                    "content": self.pending_tool_results.get(
                        call["tool_call_id"], _FALLBACK_RESULT
                    ),
                    **self._result_extra(call["tool_call_id"]),
                }
                for call in self.pending_tool_calls
            ]
            self._emit(
                steps,
                source="agent",
                timestamp=None,
                message="\n\n".join(self.pending_text),
                reasoning="\n\n".join(self.pending_thinking) or None,
                model_name=self.pending_model or self.model_name,
                tool_calls=list(self.pending_tool_calls) or None,
                observation={"results": observations} if observations else None,
                metrics=self._step_metrics(),
            )
        self.pending_id = None
        self.pending_model = None
        self.pending_thinking.clear()
        self.pending_text.clear()
        self.loose_parts.clear()
        self.pending_usage = None
        self.pending_tool_calls.clear()
        self.pending_call_ids.clear()
        self.pending_tool_results.clear()
        self.pending_tool_errors.clear()
        self.saw_content = False

    def _step_metrics(self) -> dict[str, Any] | None:
        """The pending turn's token counts as its step reports them."""
        return _metrics(self.pending_usage)

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        source: str,
        timestamp: str | None,
        message: str,
        reasoning: str | None = None,
        model_name: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        observation: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": timestamp,
            "source": source,
            "message": message,
        }
        if source == "agent":
            step["llm_call_count"] = 1
        if model_name:
            step["model_name"] = model_name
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


class ClaudeSessionProjector(IncrementalClaudeCodeProjector):
    """Fold a `~/.claude/projects` session file: read `toolUseResult`, skip injected
    meta lines, and read sidechain lines only when the file is a subagent's own."""

    def __init__(self, *, next_step_id: int = 1, subagent: bool = False) -> None:
        """Start an empty turn; *subagent* says the file is a subagent's own."""
        super().__init__(next_step_id=next_step_id)
        self.subagent = subagent
        #: Whether the newest assistant line ended its message.
        self.complete = False

    def _consume_event(
        self, event: dict[str, Any], steps: list[dict[str, Any]]
    ) -> None:
        """Fold a user or assistant line; every other line type is bookkeeping."""
        kind, message = event.get("type"), event.get("message")
        if kind not in ("user", "assistant") or not isinstance(message, dict):
            return
        # A sidechain line in the lead's own file belongs to a subagent's session.
        if event.get("isSidechain") and not self.subagent:
            return
        version = event.get("version")
        if isinstance(version, str) and version:
            self.agent_version = version
        if kind == "user":
            if event.get("isMeta"):
                return  # injected by the CLI, never typed by anyone
            if "toolUseResult" in event:
                event = {**event, "tool_use_result": event["toolUseResult"]}
        super()._consume_event(event, steps)
        content = message.get("content")
        if (
            kind == "assistant"
            and isinstance(content, list)  # the base skips a line without one
            and self.pending_id == message.get("id")
        ):
            # A thinking line carries `end_turn` too; only the text line ends it.
            self.complete = message.get("stop_reason") in _FINAL_STOP_REASONS and any(
                isinstance(block, dict) and block.get("type") == "text"
                for block in content
            )

    def _consume_assistant(
        self, message: dict[str, Any], steps: list[dict[str, Any]]
    ) -> None:
        """An API error's `<synthetic>` model never names the session's model."""
        # Review (STA-1137): the step keeps `<synthetic>` on purpose. Harbor's saved
        # trace and the stream view label it so, and the live view must match them.
        named = self.model_name
        super()._consume_assistant(message, steps)
        if message.get("model") == "<synthetic>":
            self.model_name = named

    def _step_metrics(self) -> dict[str, Any] | None:
        """A session file holds final usage, so output tokens are reported."""
        metrics = super()._step_metrics()
        if metrics is not None and self.pending_usage is not None:
            metrics["completion_tokens"] = _count(
                self.pending_usage.get("output_tokens")
            )
        return metrics

    def _flush_pending(self, steps: list[dict[str, Any]]) -> None:
        """Emit the pending turn; nothing is complete once it is gone."""
        super()._flush_pending(steps)
        self.complete = False


@dataclass(frozen=True, slots=True)
class SessionPiece:
    """What one read of a session file yields; bytes past `consumed` are read again."""

    steps: list[dict[str, Any]]
    consumed: int
    next_step_id: int
    total_tokens: int  # of these steps alone
    model_name: str | None
    agent_version: str | None


def project_claude_session(
    data: bytes,
    *,
    next_step_id: int = 1,
    subagent: bool = False,
    final: bool = False,
    force: bool = False,
) -> SessionPiece:
    """Project a session file from the last piece's end. `final` also takes a finished
    newest turn; `force` takes it, and a last line with no newline, as they are."""
    projector = ClaudeSessionProjector(next_step_id=next_step_id, subagent=subagent)
    steps: list[dict[str, Any]] = []
    consumed = start = 0
    while start < len(data):
        newline = data.find(b"\n", start)
        if newline < 0 and not (force and _is_json(data[start:])):
            break  # the CLI may still be writing this line
        stop = len(data) if newline < 0 else newline + 1
        emitted = projector.feed_line(data[start:stop].decode("utf-8", "replace"))
        steps.extend(emitted)
        # Stop only where a fresh projector would carry on as this one does.
        if projector.pending_id is None:
            consumed = stop
        elif emitted:
            consumed = start  # this line also opened the pending turn
        start = stop
    if force or (final and projector.complete):
        steps.extend(projector.feed([], finalize=True).steps)
        consumed = start
    version = projector.agent_version
    return SessionPiece(
        steps=steps,
        consumed=consumed,
        next_step_id=projector.next_step_id,
        total_tokens=sum(
            metrics["prompt_tokens"] + (metrics["completion_tokens"] or 0)
            for step in steps
            if (metrics := step.get("metrics")) is not None
        ),
        model_name=projector.model_name,
        agent_version=None if version == "unknown" else version,
    )


def _is_json(line: bytes) -> bool:
    """Whether an unterminated last line was written whole."""
    try:
        json.loads(line)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError alike
        return False
    return True


def _tool_result_text(block: dict[str, Any], native: Any) -> str:
    """The text Harbor's converter would show: content, streams, then the error note."""
    parts: list[str] = []
    content = block.get("content")
    if isinstance(content, str):
        if content.strip():
            parts.append(content.strip())
    elif isinstance(content, list):
        for item in content:
            text = item.get("text") if isinstance(item, dict) else None
            rendered = text if isinstance(text, str) else json.dumps(item)
            if rendered.strip():
                parts.append(rendered.strip())
    if isinstance(native, dict):
        chunks: list[str] = []
        stdout, stderr = native.get("stdout"), native.get("stderr")
        exit_code = native.get("exitCode") or native.get("exit_code")
        if isinstance(stdout, str) and stdout:
            chunks.append(f"[stdout]\n{stdout}".rstrip())
        if isinstance(stderr, str) and stderr:
            chunks.append(f"[stderr]\n{stderr}".rstrip())
        if exit_code not in (None, 0):
            chunks.append(f"[exit_code] {exit_code}")
        if native.get("interrupted"):
            chunks.append(f"[interrupted] {native['interrupted']}")
        if chunks:
            parts.append("\n".join(chunks))
    if block.get("is_error") is True:
        parts.append(_ERROR_NOTE)
    return "\n\n".join(parts).strip() or _FALLBACK_RESULT


def _metrics(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    cached = _count(usage.get("cache_read_input_tokens"))
    creation = _count(usage.get("cache_creation_input_tokens"))
    # Stream envelopes carry message-start usage: `output_tokens` is a
    # placeholder there, so the step reports only what the stream knows.
    metrics: dict[str, Any] = {
        "prompt_tokens": _count(usage.get("input_tokens")) + cached + creation,
        "completion_tokens": None,
        "cached_tokens": cached,
    }
    extra = {
        key: value
        for key, value in usage.items()
        if key not in {"input_tokens", "output_tokens"}
    }
    if extra:
        metrics["extra"] = extra
    return metrics


def _total_tokens(usage: Any) -> int | None:
    if not isinstance(usage, dict):
        return None
    return (
        _count(usage.get("input_tokens"))
        + _count(usage.get("cache_read_input_tokens"))
        + _count(usage.get("cache_creation_input_tokens"))
        + _count(usage.get("output_tokens"))
    )


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
