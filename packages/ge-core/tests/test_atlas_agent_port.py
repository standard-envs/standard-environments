import copy
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from types import SimpleNamespace

import litellm
import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig, TaskOS
from harbor.models.trajectories.trajectory import Trajectory


def _response(message, usage=None, cost=None):
    values = {"choices": [{"message": message}]}
    if usage is not None:
        values["usage"] = usage
    response = litellm.ModelResponse(**values)
    if cost is not None:
        response._hidden_params["response_cost"] = cost
    return response


def _call(name="read", arguments="{}", call_id="call-1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _server():
    return MCPServerConfig(name="task", transport="stdio", command="server", args=[])


def _catalog(*names):
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Use {name}",
                "parameters": {
                    "type": "object",
                    "properties": {"address": {"type": "string", "format": "ipv4"}},
                },
            },
        }
        for name in names
    ]


def _agent(tmp_path, **kwargs):
    from ge_core.benchmark_agents.atlas_agent import AtlasAgent

    values = {
        "logs_dir": tmp_path,
        "model_name": "openai/test-model",
        "mcp_servers": [_server()],
        "extra_env": {"OPENAI_API_KEY": "sk-scoped-atlas-test-key"},
    }
    values.update(kwargs)
    return AtlasAgent(**values)


def _transcript(tmp_path):
    return json.loads((tmp_path / "transcript.json").read_text())


def _trajectory(tmp_path):
    return Trajectory.model_validate_json((tmp_path / "trajectory.json").read_text())


@dataclass
class RunResult:
    model_requests: list
    tool_calls: list
    transcript: dict | None
    trajectory: Trajectory | None
    context: AgentContext
    error: BaseException | None


@pytest.fixture
def atlas_run(tmp_path, monkeypatch):
    from ge_core.benchmark_agents import atlas_agent

    async def run(
        *,
        responses,
        tools=("read",),
        results=None,
        config=None,
        model="openai/test-model",
        extra_env=None,
        context=None,
        event_log=None,
        instruction="work",
        on_model=None,
        system_prompt=None,
    ):
        model_requests = []
        tool_calls = []
        response_iter = iter(responses)
        result_iter = iter(results or [])

        class TaskTools:
            instances = 0
            discoveries = 0

            def __init__(self, environment, servers, *, timeout_sec):
                self.__class__.instances += 1
                if event_log is not None:
                    assert context.metadata["direct_port_source"]["finalized"] is False
                    event_log.append("mcp-construct")

            async def __aenter__(self):
                if event_log is not None:
                    event_log.append("mcp-enter")
                return self

            async def __aexit__(self, *args):
                if event_log is not None:
                    event_log.append("mcp-exit")
                return None

            async def list_tools(self):
                self.__class__.discoveries += 1
                if event_log is not None:
                    event_log.append("discovery")
                return copy.deepcopy(_catalog(*tools))

            async def call_tool(self, name, arguments):
                tool_calls.append((name, copy.deepcopy(arguments)))
                try:
                    result = next(result_iter)
                except StopIteration:
                    result = {"content": [{"type": "text", "text": name}]}
                if isinstance(result, BaseException):
                    raise result
                return copy.deepcopy(result)

        async def completion(**kwargs):
            model_requests.append(copy.deepcopy(kwargs))
            if event_log is not None:
                event_log.append("model")
            if on_model is not None:
                on_model()
            response = next(response_iter)
            if isinstance(response, BaseException):
                raise response
            return response

        monkeypatch.setattr(atlas_agent, "HarborTaskTools", TaskTools)
        monkeypatch.setattr(litellm, "acompletion", completion)
        context = context if context is not None else AgentContext()
        error = None
        try:
            await _agent(
                tmp_path,
                model_name=model,
                extra_env=extra_env or {"OPENAI_API_KEY": "sk-scoped-atlas-test-key"},
                agent_config_values=config,
                system_prompt=system_prompt,
            ).run(instruction, ScopedEnvironment(os=TaskOS.LINUX), context)
        except BaseException as caught:
            error = caught
        return RunResult(
            model_requests,
            tool_calls,
            _transcript(tmp_path) if (tmp_path / "transcript.json").exists() else None,
            _trajectory(tmp_path) if (tmp_path / "trajectory.json").exists() else None,
            context,
            error,
        )

    return run


async def test_mid_batch_limit_stops_later_siblings_without_task_calls(atlas_run):
    result = await atlas_run(
        tools=("one", "two", "three"),
        config={"max_tool_calls": 2},
        responses=[
            _response(
                {
                    "role": "assistant",
                    "tool_calls": [
                        _call("one", call_id="one"),
                        _call("two", call_id="two"),
                        _call("three", call_id="three"),
                    ],
                }
            )
        ],
    )

    assert [name for name, _ in result.tool_calls] == ["one", "two"]
    assert isinstance(result.error, RuntimeError)
    observed_ids = [
        message["tool_call_id"] for message in result.transcript["messages"][-2:]
    ]
    assert observed_ids == [
        "one",
        "two",
    ]


async def test_catalog_and_history_stay_raw_while_request_copies_are_transformed(
    atlas_run,
):
    result = await atlas_run(
        model="fireworks_ai/test-model",
        extra_env={"FIREWORKS_AI_API_KEY": "sk-scoped-fireworks-test-key"},
        tools=("read",),
        responses=[_response({"role": "assistant", "content": "done"})],
        system_prompt="policy",
    )

    request_tool = result.model_requests[0]["tools"][0]["function"]
    assert request_tool["strict"] is False
    assert "format" not in request_tool["parameters"]["properties"]["address"]
    artifact_tool = result.trajectory.agent.tool_definitions[0]["function"]
    assert "strict" not in artifact_tool
    assert artifact_tool["parameters"]["properties"]["address"]["format"] == "ipv4"
    assert result.transcript["messages"] == [
        {"role": "system", "content": "policy"},
        {"role": "user", "content": "work"},
        {"role": "assistant", "content": "done"},
    ]


async def test_exact_tool_limit_allows_one_final_model_decision(atlas_run):
    result = await atlas_run(
        config={"max_tool_calls": 1},
        responses=[
            _response(
                {"role": "assistant", "tool_calls": [_call(call_id="only-call")]}
            ),
            _response({"role": "assistant", "content": "done"}),
        ],
    )

    assert result.error is None
    assert len(result.model_requests) == 2
    assert result.tool_calls == [("read", {})]
    assert result.transcript["status"] == "completed"


async def test_successful_retry_keeps_usage_complete(atlas_run, monkeypatch):
    from ge_core.benchmark_agents import atlas_retry

    async def no_sleep(delay):
        return None

    monkeypatch.setattr(atlas_retry.asyncio, "sleep", no_sleep)
    result = await atlas_run(
        responses=[
            TimeoutError("try again"),
            _response(
                {"role": "assistant", "content": "done"},
                usage={"prompt_tokens": 7, "completion_tokens": 3},
            ),
        ]
    )

    assert result.error is None
    assert result.context.n_input_tokens == 7
    assert result.context.n_output_tokens == 3
    assert result.transcript["usage"]["complete"] is True


async def test_missing_tool_call_id_fails_before_side_effect(atlas_run):
    result = await atlas_run(
        responses=[_response({"role": "assistant", "tool_calls": [_call(call_id="")]})]
    )

    assert isinstance(result.error, RuntimeError)
    assert "nonempty string id" in str(result.error)
    assert result.tool_calls == []


async def test_malformed_tool_content_remains_a_safe_observation(atlas_run):
    result = await atlas_run(
        config={"tool_output_cap": 100},
        responses=[
            _response({"role": "assistant", "tool_calls": [_call()]}),
            _response({"role": "assistant", "content": "done"}),
        ],
        results=[{"content": ["bad"]}],
    )

    assert result.error is None
    tool_message = next(
        message
        for message in result.transcript["messages"]
        if message["role"] == "tool"
    )
    assert tool_message["content"] == [
        {"type": "text", "text": "Unable to parse tool call response"}
    ]


async def test_output_cap_includes_structured_content(atlas_run):
    result = await atlas_run(
        config={"tool_output_cap": 80},
        responses=[
            _response({"role": "assistant", "tool_calls": [_call()]}),
            _response({"role": "assistant", "content": "done"}),
        ],
        results=[{"content": [], "structuredContent": {"payload": "x" * 500}}],
    )

    assert result.error is None
    tool_message = next(
        message
        for message in result.transcript["messages"]
        if message["role"] == "tool"
    )
    text = tool_message["content"][0]["text"]
    assert len(text) <= 80
    assert "truncated" in text


async def test_output_cap_includes_serialized_resource_content(atlas_run):
    result = await atlas_run(
        config={"tool_output_cap": 80},
        responses=[
            _response({"role": "assistant", "tool_calls": [_call()]}),
            _response({"role": "assistant", "content": "done"}),
        ],
        results=[
            {
                "content": [
                    {
                        "type": "resource_link",
                        "uri": "https://example.com/" + "x" * 500,
                    }
                ]
            }
        ],
    )

    assert result.error is None
    tool_message = next(
        message
        for message in result.transcript["messages"]
        if message["role"] == "tool"
    )
    text = tool_message["content"][0]["text"]
    assert len(text) <= 80
    assert "truncated" in text
    assert "example.com" not in text


def test_cap_notice_is_included_within_the_cap():
    from ge_core.benchmark_agents.atlas_messages import cap_tool_content

    capped = cap_tool_content([{"type": "text", "text": "x" * 500}], 80)

    assert len(capped[0]["text"]) <= 80
    assert "truncated" in capped[0]["text"]


def test_cap_remains_bounded_when_only_part_of_the_separator_fits():
    from ge_core.benchmark_agents.atlas_messages import cap_tool_content

    capped = cap_tool_content([{"type": "text", "text": "x" * 500}], 49)

    assert len(capped[0]["text"]) <= 49


def test_compaction_removes_deferred_images_from_old_turns():
    from ge_core.benchmark_agents.atlas_messages import compact_messages

    def turn(call_id, image):
        return [
            {"role": "assistant", "tool_calls": [_call(call_id=call_id)]},
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": [{"type": "text", "text": "image returned"}],
            },
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": image}}],
            },
        ]

    messages = [
        {"role": "user", "content": "work"},
        *turn("one", "data:image/png;base64,old"),
        *turn("two", "data:image/png;base64,middle"),
        *turn("three", "data:image/png;base64,recent"),
    ]

    compacted = compact_messages(messages, current_turn=3)
    serialized = json.dumps(compacted)
    assert "base64,old" not in serialized
    assert "base64,middle" in serialized
    assert "base64,recent" in serialized


def test_compaction_removes_images_from_old_anthropic_tool_messages():
    from ge_core.benchmark_agents.atlas_messages import compact_messages

    def turn(call_id, image):
        return [
            {"role": "assistant", "tool_calls": [_call(call_id=call_id)]},
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": [
                    {"type": "text", "text": f"evidence-{call_id}"},
                    {"type": "image_url", "image_url": {"url": image}},
                ],
            },
        ]

    messages = [
        {"role": "user", "content": "work"},
        *turn("one", "data:image/png;base64,old"),
        *turn("two", "data:image/png;base64,middle"),
        *turn("three", "data:image/png;base64,recent"),
    ]

    compacted = compact_messages(messages, current_turn=3)
    serialized = json.dumps(compacted)
    assert "base64,old" not in serialized
    assert "evidence-one" in serialized
    assert "image omitted" in serialized.lower()
    assert "base64,middle" in serialized
    assert "base64,recent" in serialized


def test_retry_after_http_date_is_honored(monkeypatch):
    from ge_core.benchmark_agents import atlas_retry

    now = 1_800_000_000.0
    retry_at = format_datetime(datetime.fromtimestamp(now + 10, UTC), usegmt=True)
    error = RuntimeError("rate limited")
    error.status_code = 429
    error.response = SimpleNamespace(headers={"Retry-After": retry_at})
    monkeypatch.setattr(atlas_retry.time, "time", lambda: now)

    assert atlas_retry._inner_delay(error, 0) == pytest.approx(10)
