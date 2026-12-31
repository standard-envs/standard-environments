"""Shape rows (414): one `EventShape` per CLI whose live log is a retained fixture.
A row is data; add one here with its fixture, never a projector class."""

from __future__ import annotations

from dataclasses import replace

from ge_cli_core.universal_projection import EventRule, EventShape

_IGNORE = EventRule(role="ignore")

HARNESS_SHAPES: dict[str, EventShape] = {
    # pi --mode json: message_end carries the whole assistant message (text,
    # thinking, toolCall blocks); tool_execution_end the result; turn_end closes.
    "pi": EventShape(
        kind=("type", "message.role"),
        rules={
            "message_end.user": EventRule(
                role="user", text="message.content[type=text].text"
            ),
            "message_end.assistant": EventRule(
                text="message.content[type=text].text",
                thinking="message.content[type=thinking].thinking",
                calls="message.content[type=toolCall]",
                call_id="id",
                call_name="name",
                call_args="arguments",
                model="message.model",
                usage="message.usage",
            ),
            "tool_execution_end": EventRule(
                result_id="toolCallId",
                result="result.content",
                result_error="isError",
            ),
            "turn_end.assistant": EventRule(boundary=True),
        },
    ),
    # GitHub Copilot CLI --output-format json: an assistant.message opens a
    # turn with its tool requests; tool.execution_complete pairs by id.
    "copilot-cli": EventShape(
        kind=("type",),
        rules={
            "session.tools_updated": EventRule(role="ignore", model="data.model"),
            "user.message": EventRule(role="user", text="data.content"),
            "assistant.message": EventRule(
                opens=True,
                text="data.content",
                thinking="data.reasoningText",
                calls="data.toolRequests[]",
                call_id="toolCallId",
                call_name="name",
                call_args="arguments",
            ),
            "tool.execution_complete": EventRule(
                result_id="data.toolCallId", result="data.result.content"
            ),
        },
    ),
    # Cline CLI: agent_event wrapper; content_end is a finished block. A usage event is
    # one call (`total…` keys are run totals); run_result.usage is their sum, unread.
    "cline-cli": EventShape(
        kind=("type", "event.type", "event.contentType"),
        rules={
            "agent_event.content_end.reasoning": EventRule(thinking="event.reasoning"),
            "agent_event.content_end.text": EventRule(text="event.text"),
            "agent_event.content_start.tool": EventRule(
                call_id="event.toolCallId",
                call_name="event.toolName",
                call_args="event.input",
            ),
            "agent_event.content_end.tool": EventRule(
                result_id="event.toolCallId", result="event.output"
            ),
            "agent_event.iteration_end": EventRule(boundary=True),
            "agent_event.done": EventRule(text="event.text", boundary=True),
            "agent_event.usage": EventRule(
                role="ignore", usage="event", cumulative="total"
            ),
            "run_result": EventRule(role="ignore", model="model.id"),
        },
    ),
    # Kimi CLI: JSON-RPC events; ContentPart streams text and thinking.
    "kimi-cli": EventShape(
        kind=("params.type", "params.payload.type"),
        rules={
            "TurnBegin": EventRule(role="user", text="params.payload.user_input"),
            "StatusUpdate": EventRule(
                role="ignore", usage="params.payload.token_usage"
            ),
            "ContentPart.text": EventRule(text="params.payload.text", delta=True),
            "ContentPart.think": EventRule(thinking="params.payload.think", delta=True),
            "ToolCall.function": EventRule(
                call_id="params.payload.id",
                call_name="params.payload.function.name",
                call_args="params.payload.function.arguments",
            ),
            "ToolResult": EventRule(
                result_id="params.payload.tool_call_id",
                result="params.payload.return_value.message|params.payload.return_value.output",
                result_error="params.payload.return_value.is_error",
            ),
            "StepBegin": EventRule(boundary=True),
            "TurnEnd": EventRule(boundary=True),
        },
    ),
    # Kimi Code: chat-completions shaped lines keyed by role.
    "kimi-code": EventShape(
        kind=("role", "type"),
        rules={
            "meta.system.version": EventRule(role="ignore", version="version"),
            "meta.session.resume_hint": _IGNORE,
            "assistant": EventRule(
                opens=True,
                text="content",
                calls="tool_calls[]",
                call_id="id",
                call_name="function.name",
                call_args="function.arguments",
            ),
            "tool": EventRule(result_id="tool_call_id", result="content"),
        },
    ),
    # OpenCode and MiMo share the OpenCode event stream: parts under `part`.
    "opencode": EventShape(
        kind=("type",),
        rules={
            "step_start": _IGNORE,
            "reasoning": EventRule(thinking="part.text"),
            "text": EventRule(text="part.text"),
            "tool_use": EventRule(
                call_id="part.callID",
                call_name="part.tool",
                call_args="part.state.input",
                result_id="part.callID",
                result="part.state.output",
            ),
            "step_finish": EventRule(usage="part.tokens", boundary=True),
        },
    ),
    # Antigravity CLI --print: step updates keyed by step type and state.
    "antigravity-cli": EventShape(
        kind=("event", "step_update.step_type", "step_update.state"),
        session="conversation_id|step_update.conversation_id",
        rules={
            "init": EventRule(role="ignore", model="init.model"),
            "step_update.user_input.DONE": _IGNORE,
            "step_update.system_message.DONE": _IGNORE,
            "step_update.agent_response.ACTIVE": EventRule(
                text="step_update.text_delta", delta=True
            ),
            "step_update.agent_response.DONE": EventRule(
                usage="step_update.usage", boundary=True
            ),
            "step_update.tool.ACTIVE": _IGNORE,
            "step_update.tool.DONE": EventRule(
                call_id="step_update.step_index",
                call_name="step_update.tool_info.parameters.ToolName|step_update.tool_name",
                call_args="step_update.tool_info.parameters",
                result_id="step_update.step_index",
                result="step_update.tool_info.output",
            ),
            "step_update.tool.ERROR": EventRule(
                call_id="step_update.step_index",
                call_name="step_update.tool_info.parameters.ToolName|step_update.tool_name",
                call_args="step_update.tool_info.parameters",
                result_id="step_update.step_index",
                result="step_update.tool_info.output"
                "|step_update.tool_info.error.message|step_update.state",
                error=True,
            ),
            "result": EventRule(text="result.response", replay=True, boundary=True),
        },
    ),
}
HARNESS_SHAPES["mimo"] = HARNESS_SHAPES["opencode"]

# V2's inherited part paths match V1, but step_start may close an unfinished turn.
_V2_TOOL = replace(HARNESS_SHAPES["opencode"].rules["tool_use"], merge_calls_by_id=True)
HARNESS_SHAPES["opencode-v2"] = EventShape(
    kind=("type", "part.state.status"),
    rules={
        **HARNESS_SHAPES["opencode"].rules,
        "step_start": EventRule(opens=True),
        "tool_use": _V2_TOOL,
        "tool_use.completed": _V2_TOOL,
        "tool_use.error": replace(_V2_TOOL, result="part.state.error", error=True),
        "tool_use.pending": replace(_V2_TOOL, result=None),
        "tool_use.running": replace(_V2_TOOL, result=None),
    },
    prose="drop",
)

# Kiro stream-json wraps ACP updates, with later tool identities and results.
_KIRO_CALL_ID = "data.update.toolCallId"
_KIRO_INPUT = "data.update.rawInput"
_KIRO_CALL = EventRule(
    call_id=_KIRO_CALL_ID,
    call_name="data.update.title|data.update.kind",
    call_name_id_separator="_tooluse_",
    merge_calls_by_id=True,
    call_args=_KIRO_INPUT,
)
_KIRO_UPDATE = EventRule(call_update_id=_KIRO_CALL_ID, call_update_args=_KIRO_INPUT)
_KIRO_RESULT = replace(
    _KIRO_UPDATE,
    result_id=_KIRO_CALL_ID,
    result="data.update.rawOutput|data.update.content[].content.text",
)
_KIRO_FINISHED_CALL = replace(
    _KIRO_CALL, result_id=_KIRO_CALL_ID, result=_KIRO_RESULT.result
)
_KIRO_PREFIX = "sessionUpdate."
HARNESS_SHAPES["kiro-cli"] = EventShape(
    kind=(
        "type",
        "data.update.sessionUpdate",
        "data.update._meta.kiro.kind",
        "data.update.status",
    ),
    rules={
        _KIRO_PREFIX + "config_option_update": EventRule(
            role="ignore",
            model="data.update.configOptions[category=model].currentValue",
            model_from_list=True,
        ),
        _KIRO_PREFIX + "agent_message_chunk": EventRule(
            text="data.update.content.text", delta=True, opens_after_calls=True
        ),
        _KIRO_PREFIX + "agent_thought_chunk": EventRule(
            thinking="data.update.content.text", delta=True, opens_after_calls=True
        ),
        **{
            _KIRO_PREFIX + name: _KIRO_CALL
            for name in ("tool_call", "tool_call.pending", "tool_call.in_progress")
        },
        **{
            _KIRO_PREFIX + name: _KIRO_UPDATE
            for name in (
                "tool_call_update",
                "tool_call_update.pending",
                "tool_call_update.in_progress",
            )
        },
        _KIRO_PREFIX + "tool_call.completed": _KIRO_FINISHED_CALL,
        _KIRO_PREFIX + "tool_call.failed": replace(_KIRO_FINISHED_CALL, error=True),
        _KIRO_PREFIX + "tool_call_update.completed": _KIRO_RESULT,
        _KIRO_PREFIX + "tool_call_update.failed": replace(_KIRO_RESULT, error=True),
        _KIRO_PREFIX + "session_info_update.pending_interaction": EventRule(
            call_update_id="data.update._meta.kiro.pendingInteraction.toolCallId",
            call_update_name="data.update._meta.kiro.pendingInteraction._meta.kiro.toolId",
        ),
        _KIRO_PREFIX + "session_info_update.turn_completion": EventRule(boundary=True),
        _KIRO_PREFIX + "session_info_update.turn_end": EventRule(boundary=True),
        "runFinished": EventRule(boundary=True),
    },
    prose="drop",
)
