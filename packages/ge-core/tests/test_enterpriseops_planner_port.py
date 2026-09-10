# ruff: noqa: E501 -- Independent exact-template fixtures retain source text.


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
from ge_core.benchmark_agents.enterpriseops_planner import (
    EnterpriseOpsPlannerReActAgent,
)

CATALOG = json.loads(
    '[{"type":"function","function":{"name":"inspect","description":"Inspect",'
    '"parameters":{"type":"object","properties":{"maybe":{"type":["string","null"]}},'
    '"required":["maybe"]}}}]'
)


def _server():
    return MCPServerConfig(name="task", transport="stdio", command="serve")


def _call(call_id="c1", arguments="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "inspect", "arguments": arguments},
    }


def _response(content, *, tool_calls=None, usage=None):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    response = {"choices": [{"message": message}]}
    if usage is not None:
        response["usage"] = usage
    return response


def _has_key(value, key):
    if isinstance(value, dict):
        return key in value or any(_has_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_has_key(item, key) for item in value)
    return False


@pytest.fixture
def planner_run(tmp_path, monkeypatch):
    async def run(
        replies=None,
        *,
        plan="Inspect first, then update.",
        answer="Done",
        catalog=CATALOG,
        results=(),
        agent_kwargs=None,
    ):
        if replies is None:
            replies = [
                _response(plan, usage={"prompt_tokens": 3, "completion_tokens": 2}),
                _response(answer, usage={"prompt_tokens": 4, "completion_tokens": 1}),
            ]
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
                return deepcopy(
                    next(results, {"content": [{"type": "text", "text": "ok"}]})
                )

        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            value = next(replies)
            if isinstance(value, BaseException):
                raise value
            return deepcopy(value)

        monkeypatch.setattr(enterpriseops_react, "HarborTaskTools", TaskTools)
        monkeypatch.setattr(enterpriseops_react.litellm, "acompletion", completion)
        values = {
            "logs_dir": tmp_path,
            "model_name": "openai/test-model",
            "mcp_servers": [_server()],
            "system_prompt": "policy",
            "extra_env": {
                "OPENAI_API_KEY": "model-canary",
                "TASK_TOKEN": "task-token",
            },
        }
        values.update(agent_kwargs or {})
        agent = EnterpriseOpsPlannerReActAgent(**values)
        context, error = AgentContext(), None
        try:
            with environment.scoped_exec_env(agent.extra_env):
                await agent.run("work", environment, context)
        except BaseException as caught:
            error = caught
        transcript = json.loads((tmp_path / "transcript.json").read_text())
        trajectory = Trajectory.model_validate_json(
            (tmp_path / "trajectory.json").read_text()
        )
        return SimpleNamespace(
            agent=agent,
            calls=calls,
            context=context,
            error=error,
            lifecycle=lifecycle,
            requests=requests,
            transcript=transcript,
            trajectory=trajectory,
        )

    return run


async def test_executor_keeps_serial_observations_and_execution_phases(planner_run):
    result = await planner_run(
        replies=[
            _response("plan"),
            _response(None, tool_calls=[_call("one"), _call("two", '{"n": 2}')]),
            _response("done"),
        ],
        results=[{"content": [{"type": "text", "text": "one"}]}, {"second": 2}],
    )
    assert result.error is None
    assert result.calls == [("inspect", {}), ("inspect", {"n": 2})]
    assert "tools" not in result.requests[0]
    assert result.requests[1]["tools"][0]["function"]["name"] == "inspect"
    observed = result.requests[2]["messages"][-3:]
    assert [message["tool_call_id"] for message in observed[1:]] == ["one", "two"]
    assert [message["phase"] for message in result.transcript["messages"]] == [
        "planning",
        "planning",
        "execution",
        "execution",
        "execution",
        "execution",
        "execution",
        "execution",
    ]
    assert not any(_has_key(request, "phase") for request in result.requests)
    assistant_step = result.trajectory.steps[4]
    assert [
        item.extra["native_fields"]["phase"]
        for item in assistant_step.observation.results
    ] == ["execution", "execution"]
