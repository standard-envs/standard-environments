"""Claude Code stream-json and session files to live-ATIF steps (414, STA-1137)."""

from __future__ import annotations

import json
import logging
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ge_cli_core.codex_projection import (
    MISSING_RESULT_KEY,
    CostEstimator,
    Projection,
    ProjectionState,
    SessionUsageAccumulator,
    join_loose_parts,
)

logger = logging.getLogger(__name__)

_FALLBACK_RESULT = "[no output recorded]"
_ERROR_NOTE = "[error] tool reported failure"
#: `tool_use_result` keys Harbor folds into the result text; the rest is metadata.
_STREAM_KEYS = ("stdout", "stderr", "exitCode", "exit_code", "interrupted")
#: The model Claude Code names in the row it writes for an API error.
SYNTHETIC_MODEL = "<synthetic>"
#: Stop reasons a message ends on; a `tool_use` turn still waits for its results.
_FINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "max_tokens", "refusal"})


def mark_aborted(step: dict[str, Any]) -> None:
    """Mark a cancelled step with the value Harbor writes for saved Pi runs."""
    step.setdefault("extra", {})["stop_reason"] = "aborted"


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
        # Taken for the factory protocol, unused: the cost shown is the CLI's own, and
        # the live estimator reads Codex's cache keys, missing Claude's cache tokens.
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.total_cost_usd: float | None = None
        self._usage = SessionUsageAccumulator()
        self.pending_id: str | None = None
        self.pending_timestamp: str | None = None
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
            # claude-code.txt also takes the CLI's stderr, so plain text is expected
            # and raising for *strict* would end the view.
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
                self._consume_assistant(message, event.get("timestamp"), steps)
        elif kind == "user":
            message = event.get("message")
            if isinstance(message, dict):
                self._consume_user(event, message, steps)
        elif kind == "result":
            self._flush_pending(steps)
            self._consume_result(event)

    def restore_totals(
        self,
        total_tokens: int | None,
        estimated_cost_usd: float | None,
        *,
        rotated: bool = False,
    ) -> None:
        """Restore durable token/cost baselines on rotation or fallback recovery."""
        self._usage.restore(total_tokens, estimated_cost_usd, rotated=rotated)
        self.total_usage = self._usage.aggregate_usage()
        self.total_cost_usd = self._usage.total_cost_usd()

    def export_usage_state(self) -> dict[str, Any]:
        """Export exact session-level accumulator state for local crash recovery."""
        return self._usage.export_state()

    def load_usage_state(self, state: Mapping[str, Any]) -> bool:
        """Load exact session-level accumulator state from local crash recovery."""
        if not self._usage.load_state(state):
            return False
        self.total_usage = self._usage.aggregate_usage()
        self.total_cost_usd = self._usage.total_cost_usd()
        return True

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        """Return *steps* with accumulated Claude tokens and reported USD cost."""
        tokens = self._usage.total_tokens()
        if tokens is None and self.total_usage is not None:
            tokens = _total_tokens(self.total_usage)
        cost = self._usage.total_cost_usd()
        if cost is None:
            cost = self.total_cost_usd
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "claude-code",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=tokens,
            estimated_cost_usd=cost,
        )

    def _consume_init(self, event: dict[str, Any]) -> None:
        """Start a Claude session and record its reported model and CLI version."""
        session_id = event.get("session_id")
        self._usage.start_session(
            session_id if isinstance(session_id, str) and session_id else None
        )
        model = event.get("model")
        if isinstance(model, str) and model:
            self.model_name = model
        version = event.get("claude_code_version")
        if isinstance(version, str) and version:
            self.agent_version = version

    def _consume_assistant(
        self, message: dict[str, Any], timestamp: object, steps: list[dict[str, Any]]
    ) -> None:
        """Group blocks by message ID and keep the earliest log time, as Harbor does."""
        msg_id = message.get("id")
        content = message.get("content")
        if not isinstance(msg_id, str) or not isinstance(content, list):
            return
        if self.pending_id is not None and self.pending_id != msg_id:
            self._flush_pending(steps)
        self.pending_id = msg_id
        if (
            isinstance(timestamp, str)
            and timestamp
            and (self.pending_timestamp is None or timestamp < self.pending_timestamp)
        ):
            self.pending_timestamp = timestamp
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
        """Record one Claude result event's cumulative usage and cost."""
        usage = event.get("usage")
        usage_dict = usage if isinstance(usage, dict) else None
        tokens = _total_tokens(usage_dict) if usage_dict is not None else None
        session_id = event.get("session_id")
        self._usage.record(
            usage_dict,
            total_tokens=tokens,
            cost_usd=event.get("total_cost_usd"),
            session_id=(
                session_id if isinstance(session_id, str) and session_id else None
            ),
            model_name=self.model_name,
        )
        self.total_usage = self._usage.aggregate_usage()
        self.total_cost_usd = self._usage.total_cost_usd()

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
                timestamp=self.pending_timestamp,
                message="\n\n".join(self.pending_text),
                reasoning="\n\n".join(self.pending_thinking) or None,
                model_name=self.pending_model or self.model_name,
                tool_calls=list(self.pending_tool_calls) or None,
                observation={"results": observations} if observations else None,
                metrics=self._step_metrics(),
            )
        self.pending_id = None
        self.pending_timestamp = None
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

    def __init__(
        self,
        *,
        next_step_id: int = 1,
        subagent: bool = False,
        sent_id: str | None = None,
    ) -> None:
        """Start an empty turn; *subagent* says the file is a subagent's own, and
        *sent_id* names a reply whose usage an earlier read already counted."""
        super().__init__(next_step_id=next_step_id)
        self.subagent = subagent
        self.sent_id = sent_id
        #: Whether the newest assistant line ended its message.
        self.complete = False

    def consume_line(self, line: SessionLine, steps: list[dict[str, Any]]) -> None:
        """Preserve turn boundaries without feeding excluded content or metadata."""
        event = line.event
        if line.visible:
            self._consume_event(event, steps)
            return
        if event.get("isSidechain") and not self.subagent:
            return
        message = event.get("message")
        if not isinstance(message, dict):
            return
        content = message.get("content")
        if event.get("type") == "assistant" and isinstance(content, list):
            # Hold this ID until the next turn so a later fragment cannot escape.
            self._consume_assistant(
                {"id": message.get("id"), "content": []}, None, steps
            )
        elif _user_text(event) is not None:
            self._flush_pending(steps)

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
            reason = message.get("stop_reason")
            self.complete = (
                reason in _FINAL_STOP_REASONS
                and any(
                    isinstance(block, dict) and block.get("type") == "text"
                    for block in content
                )
            ) or (
                self.subagent and reason == "tool_use" and bool(self.pending_call_ids)
            )

    def _emit_user(
        self, event: dict[str, Any], text: str, steps: list[dict[str, Any]]
    ) -> None:
        """Mark the held reply when the line says the user cancelled it. A line naming
        another message cancelled a reply the file never got. Claude Code 2.1.354 fired
        no PostToolBatch for a cancelled call, so that reply is held (2026-12-23)."""
        named = event.get("interruptedMessageId", self.pending_id)
        ours = named == self.pending_id and self.saw_content
        if ours and text.startswith(_INTERRUPTED):
            self._flush_pending(steps)
            mark_aborted(steps[-1])
        super()._emit_user(event, text, steps)
        if not _opens_turn(event):
            steps[-1]["source"] = "system"

    def _consume_assistant(
        self, message: dict[str, Any], timestamp: object, steps: list[dict[str, Any]]
    ) -> None:
        """An API error's `<synthetic>` model never names the session's model."""
        # The step itself keeps `<synthetic>`: Harbor's saved trace and the stream
        # view label it so, and the live view must match them.
        named = self.model_name
        super()._consume_assistant(message, timestamp, steps)
        if message.get("model") == SYNTHETIC_MODEL:
            self.model_name = named

    def _step_metrics(self) -> dict[str, Any] | None:
        """A session file holds final usage, so output tokens are reported. Each line
        of a reply repeats that usage, so a line after its reply was sent adds none."""
        if self.sent_id is not None and self.pending_id == self.sent_id:
            return None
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
class TracingPeriods:
    """UTC switch times, alternating off and on from an initially enabled project."""

    boundaries: tuple[float, ...] = ()
    damaged: bool = False

    @property
    def off(self) -> bool:
        """An unmatched off boundary disables this project."""
        return bool(len(self.boundaries) % 2)

    def interval(self, timestamp: object) -> int | None:
        """Return the interval of a Claude timestamp, odd while off."""
        instant = _instant(timestamp)
        return None if instant is None else bisect_right(self.boundaries, instant)

    def begin(
        self, known: dict[str, Any], previous: int | None, *, subagent: bool
    ) -> None:
        """Before a read, mark a log read from its start. In any other with no turn
        saved, as an earlier build left it, the first one is unknown."""
        if "turns" in known or "unopened" in known:
            return
        if previous is None:
            known["unopened"] = True
        else:
            self.open_turn(known, None, subagent=subagent)

    def open_turn(
        self, known: dict[str, Any], now: Any, sent: Any = None, *, subagent: bool
    ) -> None:
        """Keep the first prompt of each interval in *known*. A sub-agent's counts only
        after one of its parent's there, and never if its first was not seen public."""
        here, at = self.interval(now), _instant(now)
        if here and here % 2 == 0 and type(sent) in (int, float):
            off, on = self.boundaries[here - 2 : here]
            if 0 < sent < on * 1000:
                # Queued before tracing came back: its turn belongs to the off period.
                here, at = here - 1, max(sent / 1000, off)
                now = datetime.fromtimestamp(at, UTC).isoformat()
        parent = known.get("parent")
        child = subagent or parent is not None
        known.pop("unopened", None)
        if child and "turns" in known and not any(known["turns"]):
            return
        turns = known.setdefault("turns", [])
        if at is None:
            # It may be from before a switch. As the first, None is in no interval.
            known["turns"] = turns or [None]
            return
        if self._within(here, turns):
            return
        born = self.interval(turns[0]) if turns else here
        if child and born and born % 2:
            known["turns"] = []
        elif parent is None or any(
            (_instant(turn) or 0) <= at for turn in self._within(here, parent)
        ):
            if parent and not turns and not self._within(here, parent[:1]):
                # A fork inherits the parent's earlier turns, so its own start is None.
                turns = [None]
            known["turns"] = [*turns, now]

    def shows(self, interval: int | None, known: dict[str, Any], recap: bool) -> bool:
        """Whether tracing is on and a known turn began since. A *recap* needs the
        first prompt since then too."""
        if not self.boundaries:
            return True
        turns = known.get("turns") or []
        on = interval is not None and interval % 2 == 0
        return on and bool(self._within(interval, turns[:1] if recap else turns))

    def _within(
        self, interval: int | None, turns: list[str | None] | None
    ) -> list[str | None]:
        """Those of *turns* that fall in *interval*."""
        return [turn for turn in turns or () if self.interval(turn) == interval]


def _instant(timestamp: object) -> float | None:
    """The time a record gives, or None without a zone to place it by."""
    if not isinstance(timestamp, str):
        return None
    try:
        instant = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return None if instant.tzinfo is None else instant.timestamp()


#: How Claude Code starts the line it writes when the user cancels.
_INTERRUPTED = "[Request interrupted by user"
#: How the text starts on user lines that Claude Code writes itself.
_NOT_TYPED = (
    _INTERRUPTED,
    "<bash-stdout>",
    "<bash-stderr>",
    "<command-name>",
    "<local-command-",
    "<task-notification>",
)


def _user_text(event: dict[str, Any]) -> str | None:
    """The first text of a user line, or None for tool results and injected lines."""
    message = event.get("message")
    if event.get("type") != "user" or event.get("isMeta"):
        return None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "text":
            return str(block.get("text") or "")
    return None


def _recaps(event: dict[str, Any]) -> bool:
    """Whether Claude Code wrote this user line from earlier work: a compaction
    summary, or the notice that a background task finished."""
    text = _user_text(event) or ""
    return bool(event.get("isCompactSummary")) or text.startswith("<task-notification>")


def _opens_turn(event: dict[str, Any]) -> bool:
    """Whether a person, or a sub-agent's parent, wrote this line as a prompt."""
    text = (_user_text(event) or "").strip()
    system = event.get("isCompactSummary") or event.get("promptSource") == "system"
    return bool(text) and not system and not text.startswith(_NOT_TYPED)


def _starts_work(event: dict[str, Any]) -> bool:
    """Whether a lead works from here without a person's prompt: a program woke it, a
    summary continues another log, or its reply is all there is."""
    if event.get("isSidechain"):
        return False
    woken = event.get("promptSource") == "system" or event.get("isCompactSummary")
    return event.get("type") == "assistant" or bool(woken and _user_text(event))


@dataclass(slots=True)
class SessionLine:
    """A parsed record and its original end offset, including excluded bytes."""

    event: dict[str, Any]
    stop: int
    interval: int | None
    visible: bool = True


def session_lines(
    data: bytes,
    periods: TracingPeriods,
    *,
    previous: int | None = None,
    force: bool = False,
    subagent: bool = False,
    known: dict[str, Any],
) -> list[SessionLine]:
    """Keep each message and its results together for live and saved traces, and add
    the prompts that open turns to *known*."""
    events: list[tuple[dict[str, Any], int]] = []
    start = 0
    while start < len(data):
        newline = data.find(b"\n", start)
        if newline < 0 and not (force and _is_json(data[start:])):
            break
        stop = len(data) if newline < 0 else newline + 1
        try:
            event = json.loads(data[start:stop].decode("utf-8", "replace"))
        except ValueError:
            event = {}
        if not isinstance(event, dict):
            event = {}
        events.append((event, stop))
        start = stop
    periods.begin(known, previous, subagent=subagent)
    if periods.boundaries and previous is None:
        # Lines before the first date take its interval; without one, wait for it.
        dates = (periods.interval(event.get("timestamp")) for event, _ in events)
        previous = next((date for date in dates if date is not None), None)
        if previous is None:
            return []
    lines: list[SessionLine] = []
    for event, stop in events:
        interval = periods.interval(event.get("timestamp"))
        if interval is not None:
            previous = interval
        if _opens_turn(event) and (subagent or not event.get("isSidechain")):
            sent = event.get("sentAtMs")
            periods.open_turn(known, event.get("timestamp"), sent, subagent=subagent)
        recap = _recaps(event)
        # Judged first, as a recap that opens the log's turn may repeat work before it.
        visible = recap and periods.shows(interval, known, recap)
        if "turns" not in known and not subagent and _starts_work(event):
            at = None if event.get("isCompactSummary") else event.get("timestamp")
            periods.open_turn(known, at, subagent=False)
        if not recap:
            visible = periods.shows(interval, known, recap)
        lines.append(SessionLine(event, stop, previous, visible))
    if not periods.boundaries:
        return lines

    replies: dict[str, list[SessionLine]] = {}
    calls: dict[str, str] = {}
    for line in lines:
        message = line.event.get("message")
        if not isinstance(message, dict):
            continue
        msg_id = message.get("id")
        if line.event.get("type") != "assistant" or not isinstance(msg_id, str):
            msg_id = None
        else:
            replies.setdefault(msg_id, []).append(line)
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if (
                msg_id is not None
                and block.get("type") == "tool_use"
                and isinstance(block.get("id"), str)
            ):
                calls[block["id"]] = msg_id
            if block.get("type") == "tool_result":
                call = block.get("tool_use_id")
                if isinstance(call, str) and call in calls:
                    replies[calls[call]].append(line)
                else:
                    line.visible = False
    for reply in replies.values():
        if any(
            line.interval != reply[0].interval or not line.visible for line in reply
        ):
            for line in reply:
                line.visible = False
    return lines


@dataclass(frozen=True, slots=True)
class SessionPiece:
    """What one read of a session file yields; bytes past `consumed` are read again."""

    steps: list[dict[str, Any]]
    consumed: int
    next_step_id: int
    total_tokens: int | None  # of this piece alone; None when the log gives none
    model_name: str | None
    agent_version: str | None
    interval: int | None
    #: What the next read must know of the bytes before it, for a CLI that needs it.
    carried: dict[str, Any] | None = None


def project_claude_session(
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
    batches: Sequence[Sequence[str]] = (),
) -> SessionPiece:
    """Project a session file from the last piece's end. `final` also takes a finished
    newest turn, `batches` a reply whose calls they list, and `force` all as it is."""
    known = dict(carried or {})
    sent_id = known.pop("sent_id", None)
    projector = ClaudeSessionProjector(
        next_step_id=next_step_id, subagent=subagent, sent_id=sent_id
    )
    steps: list[dict[str, Any]] = []
    consumed = start = 0
    interval = previous
    for line in session_lines(
        data,
        periods or TracingPeriods(),
        previous=previous,
        force=force,
        subagent=subagent,
        known=known,
    ):
        pending = projector.pending_id
        projector.consume_line(line, steps)
        if projector.pending_id is None:
            consumed, interval = line.stop, line.interval
        elif pending != projector.pending_id:
            consumed, interval = start, previous
        start, previous = line.stop, line.interval
    calls = projector.pending_call_ids
    answered = calls == projector.pending_tool_results.keys()
    # A result can precede later calls of its reply, so the whole batch must be here.
    batched = answered and any(batch and calls.issuperset(batch) for batch in batches)
    if batched:
        sent_id = projector.pending_id
    # While an assistant message is pending, consumed points to its first byte.
    stopped = final and (final_before is None or consumed < final_before)
    ended = stopped and projector.complete and (not subagent or answered)
    if force or batched or ended:
        steps.extend(projector.feed([], finalize=True).steps)
        consumed, interval = start, previous
    # `known` holds the turns up to `consumed`: each prompt ends the reply before it.
    if sent_id:
        known["sent_id"] = sent_id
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
        interval=interval,
        carried=known or None,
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
