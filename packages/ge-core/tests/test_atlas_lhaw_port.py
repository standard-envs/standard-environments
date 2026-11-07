import asyncio
import importlib
import json
import threading
from collections.abc import Iterator
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig, TaskOS
from harbor.models.trajectories.trajectory import Trajectory

USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


def _module():
    return importlib.import_module("ge_core.benchmark_agents.atlas_lhaw")


def _server():
    return MCPServerConfig(name="task", transport="stdio", command="serve")


def _catalog(*names):
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Use {name}",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "target": {
                            "type": "object",
                            "additionalProperties": True,
                            "properties": {"value": {"type": "string"}},
                        }
                    },
                },
            },
        }
        for name in names
    ]


def _call(name="inspect", arguments="{}", call_id="call-1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _response(message, usage=USAGE):
    return {
        "choices": [{"message": message}],
        **({"usage": usage} if usage is not None else {}),
    }


def _agent(path, **kwargs):
    values = {
        "logs_dir": path,
        "model_name": "openai/test-model",
        "mcp_servers": [_server()],
        "extra_env": {"OPENAI_API_KEY": "model-canary", "TASK_TOKEN": "task-canary"},
    }
    values.update(kwargs)
    return _module().AtlasLHAWAgent(**values)


def _transcript(path):
    return json.loads((path / "transcript.json").read_text())


def _trajectory(path):
    return Trajectory.model_validate_json((path / "trajectory.json").read_text())


@pytest.fixture
def lhaw_run(tmp_path, monkeypatch):
    async def run(
        replies,
        *,
        tools=("inspect", "update"),
        results=(),
        agent_kwargs=None,
        context=None,
        event_log=None,
        instruction="work",
        on_model=None,
    ):
        module = _module()
        requests, calls, lifecycle = [], [], []
        replies, results = iter(replies), iter(results)
        environment = ScopedEnvironment(os=TaskOS.LINUX)

        def mark(stage):
            lifecycle.append((stage, environment._merge_env(None)))

        class TaskTools:
            instances = 0
            discoveries = 0

            def __init__(self, supplied, servers, *, timeout_sec):
                assert supplied is environment
                assert timeout_sec > 0
                self.__class__.instances += 1
                mark("construct")
                if event_log is not None:
                    assert context.metadata["direct_port_source"]["finalized"] is False
                    event_log.append("mcp-construct")

            async def __aenter__(self):
                mark("enter")
                if event_log is not None:
                    event_log.append("mcp-enter")
                return self

            async def __aexit__(self, *_):
                mark("exit")

                async def cleanup():
                    mark("cleanup")

                await asyncio.create_task(cleanup())
                if event_log is not None:
                    event_log.append("mcp-exit")

            async def list_tools(self):
                self.__class__.discoveries += 1
                mark("list")
                if event_log is not None:
                    event_log.append("discovery")
                return deepcopy(_catalog(*tools))

            async def call_tool(self, name, arguments):
                mark("call")
                calls.append((name, deepcopy(arguments)))
                value = next(results, {"content": [{"type": "text", "text": name}]})
                if isinstance(value, BaseException):
                    raise value
                return deepcopy(value)

        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            if event_log is not None:
                event_log.append("model")
            if on_model is not None:
                on_model()
            value = next(replies)
            if value == "WAIT_FOR_OUTER_TIMEOUT":
                await asyncio.Future()
            if isinstance(value, BaseException):
                raise value
            return deepcopy(value)

        monkeypatch.setattr(module, "HarborTaskTools", TaskTools)
        monkeypatch.setattr(module.litellm, "acompletion", completion)
        agent = _agent(tmp_path, **(agent_kwargs or {}))
        context = (
            context if context is not None else AgentContext(metadata={"kept": True})
        )
        error = None
        try:
            with environment.scoped_exec_env(agent.extra_env):
                await agent.run(instruction, environment, context)
        except BaseException as caught:
            error = caught
        return SimpleNamespace(
            agent=agent,
            calls=calls,
            context=context,
            discoveries=TaskTools.discoveries,
            error=error,
            instances=TaskTools.instances,
            lifecycle=lifecycle,
            requests=requests,
            transcript=(
                _transcript(tmp_path)
                if (tmp_path / "transcript.json").exists()
                else None
            ),
            trajectory=(
                _trajectory(tmp_path)
                if (tmp_path / "trajectory.json").exists()
                else None
            ),
        )

    return run


async def test_selected_catalog_one_discovery_and_raw_provider_history(lhaw_run):
    provider_message = {
        "role": "assistant",
        "content": None,
        "reasoning_content": "because",
        "provider_specific_fields": {"thought_signature": "signed"},
        "tool_calls": [_call("update", '{"value":2}', "chosen")],
    }
    result = await lhaw_run(
        [
            _response(provider_message, usage=None),
            _response({"role": "assistant", "content": "done"}),
        ],
        agent_kwargs={
            "system_prompt": "policy",
            "agent_config_values": {"enabled_tools": ["update"]},
            "orchestrator_extra_args": {"temperature": 0.2},
        },
    )

    assert result.error is None
    assert result.instances == result.discoveries == 1
    assert result.calls == [("update", {"value": 2})]
    first = result.requests[0]
    assert first["messages"] == [
        {"role": "system", "content": "policy"},
        {"role": "user", "content": "work"},
    ]
    assert [tool["function"]["name"] for tool in first["tools"]] == ["update"]
    assert first["num_retries"] == 0 and first["timeout"] == 300
    assert first["temperature"] == 0.2
    second_assistant = result.requests[1]["messages"][2]
    assert second_assistant["provider_specific_fields"] == {
        "thought_signature": "signed"
    }
    assert second_assistant["reasoning_content"] == "because"
    assert "original_message" not in second_assistant
    assert result.transcript["messages"][2] == provider_message
    assert result.transcript["usage"] == {
        "model_calls": 2,
        "reported_calls": 1,
        "complete": False,
    }
    assert result.trajectory.agent.tool_definitions == [_catalog("update")[0]]
    assert result.context.metadata["selected_tool_names"] == ["update"]
    assert result.context.metadata["decision_count"] == 2


def test_model_objects_preserve_explicit_null_fields():
    module = _module()

    class ProviderMessage:
        def model_dump(self, **kwargs):
            assert kwargs == {}
            return {"role": "assistant", "content": None, "tool_calls": [_call()]}

    response = SimpleNamespace(choices=[SimpleNamespace(message=ProviderMessage())])

    assert module.AtlasLHAWAgent._assistant_message(response)["content"] is None


def test_self_hosted_alias_skips_anthropic_and_gemini_transforms():
    module = _module()
    messages = [{"role": "user", "content": "prompt"}]
    tools = _catalog("inspect")

    request_messages, request_tools = module.lhaw_request(
        messages,
        tools,
        "openai/sh-deadbeef-claude-gemini-local",
    )

    assert request_messages == messages
    parameters = request_tools[0]["function"]["parameters"]
    assert parameters["additionalProperties"] is False
    assert "cache_control" not in request_tools[0]["function"]


def test_source_identity_includes_model_shape_policy():
    from ge_core.harbor.custom_agents import custom_agent_binding

    binding = custom_agent_binding("mcp-atlas-lhaw-python")

    assert binding is not None
    assert "models/model_shapes.py" in binding.direct_source_paths


def test_anthropic_cache_breakpoint_supports_multipart_tool_content():
    module = _module()
    messages = [
        {"role": "user", "content": "prompt"},
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": [{"type": "text", "text": "observation"}],
        },
    ]

    request_messages, _ = module.lhaw_request(
        messages, _catalog("inspect"), "anthropic/claude-test"
    )

    assert request_messages[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def _wire_cache_marks(body: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Every cache_control on a completion body, messages first, then tools."""
    found: list[tuple[Any, ...]] = []
    for index, message in enumerate(body.get("messages") or []):
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for part, block in enumerate(content):
                if isinstance(block, dict) and block.get("cache_control") is not None:
                    found.append(("block", index, part, block["cache_control"]))
        elif message.get("cache_control") is not None:
            found.append(("message", index, message["cache_control"]))
    for index, tool in enumerate(body.get("tools") or []):
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if isinstance(function, dict) and function.get("cache_control") is not None:
            found.append(("function", index, function["cache_control"]))
    return found


@pytest.fixture
def _completion_upstream() -> Iterator[tuple[list[dict[str, Any]], str]]:
    """A local chat-completions server that records each request body."""
    bodies: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        """Record the JSON body and answer with one assistant message."""

        def do_POST(self) -> None:
            """Store the request and return a tiny completion."""
            length = int(self.headers.get("Content-Length", "0"))
            bodies.append(json.loads(self.rfile.read(length)))
            payload = {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            """Drop the default access log."""
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield bodies, f"http://{host}:{port}/api/v1"
    finally:
        server.shutdown()


async def test_atlas_lhaw_claude_request_keeps_its_own_markers_when_points_are_injected(
    _completion_upstream: tuple[list[dict[str, Any]], str],
) -> None:
    """Injected points must not add breakpoints beside Atlas's own Claude marks."""
    from ge_core.models.provider_upstreams import CACHE_CONTROL_INJECTION_POINTS

    bodies, api_base = _completion_upstream
    module = _module()
    model = "openrouter/anthropic/claude-sonnet-4.5"
    messages = [
        {"role": "system", "content": "policy"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
        {"role": "user", "content": "four"},
    ]
    request_messages, request_tools = module.lhaw_request(
        messages, _catalog("inspect"), model
    )

    await litellm.acompletion(
        model=model,
        messages=request_messages,
        tools=request_tools,
        api_base=api_base,
        api_key="sk-test",
        num_retries=0,
        timeout=20,
        cache_control_injection_points=[
            dict(point) for point in CACHE_CONTROL_INJECTION_POINTS
        ],
    )

    assert len(bodies) == 1
    assert _wire_cache_marks(bodies[0]) == _wire_cache_marks(
        {"messages": request_messages, "tools": request_tools}
    )
    assert "provider" not in bodies[0]


def test_gemini_schema_transform_preserves_parameter_names():
    module = _module()
    tools = _catalog("inspect")
    parameters = tools[0]["function"]["parameters"]
    parameters["properties"]["additionalProperties"] = {"type": "string"}

    _, request_tools = module.lhaw_request([], tools, "gemini/test-model")

    transformed = request_tools[0]["function"]["parameters"]
    assert "additionalProperties" not in transformed
    assert transformed["properties"]["additionalProperties"] == {"type": "string"}


def test_gemini_schema_transform_traverses_legacy_schema_keywords():
    module = _module()
    tools = _catalog("inspect")
    parameters = tools[0]["function"]["parameters"]
    parameters["additionalItems"] = {
        "type": "object",
        "additionalProperties": False,
    }
    parameters["dependencies"] = {
        "mode": {
            "type": "object",
            "additionalProperties": False,
        },
        "labels": ["name"],
    }

    _, request_tools = module.lhaw_request([], tools, "gemini/test-model")

    transformed = request_tools[0]["function"]["parameters"]
    assert "additionalProperties" not in transformed["additionalItems"]
    assert "additionalProperties" not in transformed["dependencies"]["mode"]
    assert transformed["dependencies"]["labels"] == ["name"]


@pytest.mark.parametrize(
    "arguments", ['{"value":NaN}', '{"value":Infinity}', '{"value":1e400}']
)
async def test_nonfinite_tool_arguments_fail_before_execution(lhaw_run, arguments):
    result = await lhaw_run(
        [_response({"role": "assistant", "tool_calls": [_call(arguments=arguments)]})]
    )

    assert isinstance(result.error, RuntimeError)
    assert "valid JSON object" in str(result.error)
    assert result.calls == []


async def test_tool_call_budget_stops_large_batches(lhaw_run):
    result = await lhaw_run(
        [
            _response(
                {
                    "role": "assistant",
                    "tool_calls": [
                        _call(call_id="one"),
                        _call(call_id="two"),
                        _call(call_id="three"),
                    ],
                }
            )
        ],
        agent_kwargs={"agent_config_values": {"max_tool_calls": 2}},
    )

    assert [call[0] for call in result.calls] == ["inspect", "inspect"]
    assert isinstance(result.error, RuntimeError)
    assert "tool call limit" in str(result.error)


async def test_tool_output_byte_budget_stops_retention(lhaw_run):
    result = await lhaw_run(
        [_response({"role": "assistant", "tool_calls": [_call()]})],
        results=[{"content": [{"type": "text", "text": "x" * 500}]}],
        agent_kwargs={"agent_config_values": {"max_tool_output_bytes": 100}},
    )

    assert result.calls == [("inspect", {})]
    assert isinstance(result.error, RuntimeError)
    assert "tool output byte limit" in str(result.error)
    assert all(
        "x" * 100 not in json.dumps(message)
        for message in result.transcript["messages"]
    )


async def test_litellm_timeout_is_recorded_as_error(lhaw_run, monkeypatch):
    module = _module()

    class ProviderTimeout(Exception):
        pass

    monkeypatch.setattr(module, "LiteLLMTimeout", ProviderTimeout)
    result = await lhaw_run([ProviderTimeout("provider timed out")])

    assert isinstance(result.error, ProviderTimeout)
    assert result.transcript["status"] == "error"
    assert result.trajectory.extra["status"] == "error"
