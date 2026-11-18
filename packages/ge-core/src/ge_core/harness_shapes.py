"""Shape rows (414): one `EventShape` per CLI whose live log is a retained fixture.
A row is data; add one here with its fixture, never a projector class."""

from __future__ import annotations

from ge_core.universal_projection import EventRule, EventShape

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
