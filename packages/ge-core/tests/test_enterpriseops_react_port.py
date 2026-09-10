import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig, TaskOS
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.benchmark_agents import enterpriseops_react
from ge_core.benchmark_agents.enterpriseops_react import (
    EnterpriseOpsReActAgent,
)

CATALOG = json.loads(
    '[{"type":"function","function":{"name":"inspect","description":"Inspect",'
    '"parameters":{"type":"object","properties":{"maybe":{"type":["string","null"]}},'
    '"required":["maybe"]}}}]'
)


USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


def _server(transport="stdio"):
    if transport == "stdio":
        return MCPServerConfig(name="task", transport=transport, command="serve")
    return MCPServerConfig(name="task", transport=transport, url="http://task")


def _call(call_id="c1", name="inspect", arguments="{}"):
    function = {"name": name, "arguments": arguments}
    return {"id": call_id, "type": "function", "function": function}


def _response(message, usage=None):
    return {"choices": [{"message": message}], **({"usage": usage} if usage else {})}


def _agent(path, **kwargs):
    values = {
        "logs_dir": path,
        "model_name": "openai/test-model",
        "mcp_servers": [_server()],
        "extra_env": {"OPENAI_API_KEY": "model-canary", "TASK_TOKEN": "task-token"},
    }
    values.update(kwargs)
    return EnterpriseOpsReActAgent(**values)


def _transcript(path):
    return json.loads((path / "transcript.json").read_text())


def _trajectory(path):
    return Trajectory.model_validate_json((path / "trajectory.json").read_text())


@pytest.fixture
def agent_run(tmp_path, monkeypatch):
    async def run(replies, *, catalog=CATALOG, results=(), agent_kwargs=None):
        requests, calls, lifecycle = [], [], []
        replies, results = iter(replies), iter(results)
        environment = ScopedEnvironment(os=TaskOS.LINUX)

        def mark(stage):
            lifecycle.append((stage, environment._merge_env(None)))

        class TaskTools:
            def __init__(self, supplied, servers, *, timeout_sec):
                assert supplied is environment
                mark("construct")

            async def __aenter__(self):
                mark("enter")
                return self

            async def __aexit__(self, *_):
                mark("exit")

                async def cleanup():
                    mark("cleanup")

                await asyncio.create_task(cleanup())

            async def list_tools(self):
                mark("list")
                return deepcopy(catalog)

            async def call_tool(self, name, arguments):
                mark("call")
                calls.append((name, arguments))
                value = next(results, {"content": [{"type": "text", "text": "ok"}]})
                if isinstance(value, BaseException):
                    raise value
                return deepcopy(value)

        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            value = next(replies)
            if value == "WAIT_FOR_OUTER_TIMEOUT":
                await asyncio.Future()
            if isinstance(value, BaseException):
                raise value
            return deepcopy(value)

        monkeypatch.setattr(enterpriseops_react, "HarborTaskTools", TaskTools)
        monkeypatch.setattr(enterpriseops_react.litellm, "acompletion", completion)
        agent = _agent(tmp_path, **(agent_kwargs or {}))
        context, error = AgentContext(metadata={"kept": True}), None
        try:
            with environment.scoped_exec_env(agent.extra_env):
                await agent.run("work", environment, context)
        except BaseException as caught:
            error = caught
        return SimpleNamespace(
            calls=calls,
            context=context,
            error=error,
            lifecycle=lifecycle,
            requests=requests,
            transcript=_transcript(tmp_path),
            trajectory=_trajectory(tmp_path),
        )

    return run


async def test_raw_results_are_serial_and_reasoning_reaches_next_request(agent_run):
    raw = {
        "content": [{"type": "text", "text": "raw"}],
        "isError": True,
        "structuredContent": {"value": 3},
    }
    catalog = deepcopy(CATALOG)
    result = await agent_run(
        [
            _response(
                {
                    "role": "assistant",
                    "content": None,
                    "reasoning_details": [{"type": "thinking", "text": "why"}],
                    "reasoning_content": "because",
                    "tool_calls": [_call("one"), _call("two", arguments='{"n":2}')],
                },
                USAGE,
            ),
            _response(
                {
                    "role": "assistant",
                    "content": ["done ", {"type": "text", "text": "now"}],
                },
                USAGE,
            ),
        ],
        catalog=catalog,
        results=[raw, {"content": [], "structuredContent": {"second": True}}],
    )
    assert result.error is None
    assert result.calls == [("inspect", {}), ("inspect", {"n": 2})]
    assert result.requests[0]["messages"] == [
        {"role": "system", "content": ""},
        {"role": "user", "content": "work"},
    ]
    assert result.requests[0]["tools"][0]["function"]["parameters"]["required"] == []
    assert catalog == CATALOG
    observed = result.requests[1]["messages"][-3:]
    assert observed[0]["reasoning_details"][0]["text"] == "why"
    assert observed[0]["reasoning_content"] == "because"
    assert json.loads(observed[1]["content"]) == raw
    assert [message["tool_call_id"] for message in observed[1:]] == ["one", "two"]
    assert result.trajectory.extra["status"] == "completed"
    assert result.trajectory.agent.tool_definitions == CATALOG
    assert result.trajectory.steps[2].reasoning_content == "because"
    assert result.transcript["messages"][2]["reasoning_details"][0]["text"] == "why"
    assert (result.context.n_input_tokens, result.context.n_output_tokens) == (6, 4)


async def test_cancellation_is_not_retried_and_all_lifecycle_is_scoped(
    agent_run, tmp_path
):
    result = await agent_run([asyncio.CancelledError("stop")])
    assert (
        isinstance(result.error, asyncio.CancelledError) and len(result.requests) == 1
    )
    assert [stage for stage, _ in result.lifecycle] == [
        "construct",
        "enter",
        "list",
        "exit",
        "cleanup",
    ]
    assert [env for _, env in result.lifecycle] == [
        {"OPENAI_API_KEY": "", "TASK_TOKEN": "task-token"}
    ] * 5
    assert result.trajectory.extra["status"] == "cancelled"
    assert "model-canary" not in (tmp_path / "trajectory.json").read_text()
