import asyncio
import importlib
import json
from copy import deepcopy
from types import SimpleNamespace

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
