import copy
import json
from dataclasses import dataclass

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
