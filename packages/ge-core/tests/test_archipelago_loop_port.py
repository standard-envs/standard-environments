import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import litellm
import pytest
from direct_port_fakes import ScopedEnvironment
from direct_source_fakes import bind_source
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.benchmark_agents.task_tools import TaskToolError
from ge_core.harbor.source_identity import DirectPortSourceError


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_model_credentials_are_isolated_through_mcp_lifecycle(
    tmp_path, monkeypatch, outcome
):
    from ge_core.benchmark_agents import archipelago_loop

    configured = {
        "OPENAI_API_KEY": "model-canary",
        "OPENROUTER_API_KEY": "unused-model-canary",
        "TASK_SERVICE_TOKEN": "task-canary",
    }
    persistent = {"OPENAI_API_KEY": "colliding-task", "HF_TOKEN": "task-hf"}
    environment = ScopedEnvironment(persistent_env=persistent)
    observed = []

    def probe(stage):
        observed.append((stage, environment._merge_env({"OPENAI_API_KEY": "override"})))

    class TaskTools:
        def __init__(self, environment, servers, *, timeout_sec):
            probe("construct")

        async def __aenter__(self):
            probe("enter")
            return self

        async def __aexit__(self, *args):
            probe("exit")

            async def cleanup():
                probe("child-cleanup")

            await asyncio.create_task(cleanup())

        async def list_tools(self):
            probe("list")
            return [
                {
                    "type": "function",
                    "function": {"name": "inspect", "parameters": {"type": "object"}},
                }
            ]

        async def call_tool(self, name, arguments):
            probe("call")
            if outcome == "failed":
                raise TaskToolError("model-canary")
            if outcome == "cancelled":
                raise asyncio.CancelledError("model-canary")
            return {"content": [{"type": "text", "text": "model-canary"}]}

    responses = iter(
        [
            _response(
                {
                    "role": "assistant",
                    "tool_calls": [_tool_call(name="inspect", arguments="{}")],
                }
            ),
            _response({"role": "assistant", "content": "done model-canary"}),
        ]
    )

    async def completion(**kwargs):
        assert kwargs["api_key"] == "model-canary"
        return next(responses)

    monkeypatch.setattr(archipelago_loop, "HarborTaskTools", TaskTools)
    monkeypatch.setattr(litellm, "acompletion", completion)
    agent = _agent(tmp_path, extra_env=configured, mcp_servers=[_mcp_server()])
    with environment.scoped_exec_env(configured):
        if outcome == "completed":
            await agent.run("work model-canary", environment, AgentContext())
        else:
            error = TaskToolError if outcome == "failed" else asyncio.CancelledError
            with pytest.raises(error):
                await agent.run("work model-canary", environment, AgentContext())
        assert environment._merge_env(None) == {**persistent, **configured}
    assert environment._merge_env(None) == persistent
    assert agent.extra_env == configured
    assert [stage for stage, _ in observed] == [
        "construct",
        "enter",
        "list",
        "call",
        "exit",
        "child-cleanup",
    ]
    assert all(
        values
        == {
            "OPENAI_API_KEY": "",
            "OPENROUTER_API_KEY": "",
            "TASK_SERVICE_TOKEN": "task-canary",
            "HF_TOKEN": "task-hf",
        }
        for _, values in observed
    )
    assert _trajectory(tmp_path).extra["status"] == outcome
    assert _transcript(tmp_path)["status"] == outcome
    for artifact in ["transcript.json", "trajectory.json"]:
        assert "model-canary" not in (tmp_path / artifact).read_text()


def _agent(tmp_path, **kwargs):
    from ge_core.benchmark_agents.archipelago_loop import ArchipelagoLoopAgent

    values = {
        "logs_dir": tmp_path,
        "model_name": "openai/test-model",
        "extra_env": {"OPENAI_API_KEY": "sk-scoped-test-key"},
    }
    values.update(kwargs)
    return ArchipelagoLoopAgent(**values)


def test_loop_rejects_trajectory_resume(tmp_path):
    with pytest.raises(ValueError, match="does not support trajectory resume"):
        _agent(tmp_path, load_trajectory="prior.json")


def _response(message, usage=None, cost=None):
    values = {"choices": [{"message": message}]}
    if usage is not None:
        values["usage"] = usage
    response = litellm.ModelResponse(**values)
    if cost is not None:
        response._hidden_params["response_cost"] = cost
    return response


def _tool_call(call_id="call-1", name="exec_command", arguments=None):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": arguments or '{"command":"pwd"}',
        },
    }


def _transcript(tmp_path):
    return json.loads((tmp_path / "transcript.json").read_text())


def _trajectory(tmp_path):
    return Trajectory.model_validate_json((tmp_path / "trajectory.json").read_text())


async def test_command_result_reaches_the_next_model_turn(tmp_path, monkeypatch):
    from ge_core.benchmark_agents.archipelago_loop import ArchipelagoLoopAgent

    messages = iter(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "exec_command",
                            "arguments": '{"command":"pwd"}',
                        },
                    }
                ],
            },
            {"role": "assistant", "content": "The workspace is /app."},
        ]
    )
    requests = []

    async def completion(**kwargs):
        assert kwargs["api_key"] == "test-key"
        requests.append(json.loads(json.dumps(kwargs["messages"])))
        return litellm.ModelResponse(choices=[{"message": next(messages)}])

    async def execute(command, *, cwd=None, timeout_sec=None):
        assert command == "pwd"
        assert environment._merge_env(None) == {
            "OPENAI_API_KEY": "",
            "TASK_SERVICE_TOKEN": "task-canary",
        }
        return SimpleNamespace(stdout="/app\n", stderr="", return_code=0)

    monkeypatch.setattr(litellm, "acompletion", completion)
    environment = ScopedEnvironment(exec=execute)
    agent = ArchipelagoLoopAgent(
        logs_dir=tmp_path,
        model_name="openai/test-model",
        extra_env={"OPENAI_API_KEY": "test-key", "TASK_SERVICE_TOKEN": "task-canary"},
    )
    await agent.setup(environment)
    with environment.scoped_exec_env(agent.extra_env):
        await agent.run("Find the workspace", environment, AgentContext())
        assert environment._merge_env(None) == agent.extra_env
    assert environment._merge_env(None) is None
    assert requests[1][-1]["role"] == "tool"
    assert requests[1][-1]["tool_call_id"] == "call-1"
    assert "/app" in requests[1][-1]["content"]
    transcript = json.loads((tmp_path / "transcript.json").read_text())
    assert transcript["messages"][-1]["content"] == "The workspace is /app."
    trajectory = _trajectory(tmp_path)
    assert trajectory.extra["status"] == "completed"
    assert trajectory.agent.name == "archipelago-loop"
    assert trajectory.agent.tool_definitions[0]["function"]["name"] == "exec_command"
    assert UUID(trajectory.session_id).hex == trajectory.session_id


def _mcp_server():
    return MCPServerConfig(name="task", transport="stdio", command="serve")


@pytest.fixture(params=["loop", "truncated"])
def direct_source_agent_class(request):
    if request.param == "loop":
        from ge_core.benchmark_agents.archipelago_loop import ArchipelagoLoopAgent

        return ArchipelagoLoopAgent
    from ge_core.benchmark_agents.archipelago_truncated import (
        ArchipelagoTruncatedToolsAgent,
    )

    return ArchipelagoTruncatedToolsAgent


def _direct_source_agent(tmp_path, agent_class, *, extra_env=None):
    return agent_class(
        logs_dir=tmp_path,
        model_name="openai/test-model",
        extra_env=extra_env or {"OPENAI_API_KEY": "sk-scoped-test-key"},
    )


async def test_direct_source_finalizes_after_mcp_cleanup_and_real_writer(
    tmp_path, monkeypatch, direct_source_agent_class
):
    context = AgentContext()
    bind_source(monkeypatch, direct_source_agent_class)
    events = []

    class TaskTools:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            events.append("open")
            return self

        async def __aexit__(self, *args):
            events.append("cleanup")

        async def list_tools(self):
            return [{"type": "function", "function": {"name": "inspect"}}]

    async def completion(**kwargs):
        source = context.metadata["direct_port_source"]
        assert source["finalized"] is False
        events.append("model")
        return _response({"role": "assistant", "content": "done"})

    monkeypatch.setitem(
        direct_source_agent_class.run.__globals__, "HarborTaskTools", TaskTools
    )
    monkeypatch.setattr(litellm, "acompletion", completion)
    agent = _direct_source_agent(tmp_path, direct_source_agent_class)
    agent.mcp_servers = [_mcp_server()]
    real_write = agent._write_transcript

    def write(*args, **kwargs):
        assert events[-1] == "cleanup"
        assert context.metadata["direct_port_source"]["finalized"] is False
        events.append("writer")
        real_write(*args, **kwargs)

    monkeypatch.setattr(agent, "_write_transcript", write)
    await agent.run("work", ScopedEnvironment(), context)

    assert events == ["open", "model", "cleanup", "writer"]
    assert context.metadata["direct_port_source"]["finalized"] is True
    transcript = _transcript(tmp_path)
    assert transcript["status"] == "completed"
    assert [message["role"] for message in transcript["messages"]] == [
        "user",
        "assistant",
    ]
    assert transcript["usage"]["model_calls"] == 1
    assert (
        _trajectory(tmp_path).agent.tool_definitions[0]["function"]["name"] == "inspect"
    )


@pytest.mark.parametrize("drift", ["digest", "harbor"])
async def test_direct_source_drift_rewrites_completed_artifacts_as_failed(
    tmp_path, monkeypatch, direct_source_agent_class, drift
):
    probe = bind_source(monkeypatch, direct_source_agent_class)
    context = AgentContext()

    async def completion(**kwargs):
        return _response({"role": "assistant", "content": "done"})

    monkeypatch.setattr(litellm, "acompletion", completion)
    agent = _direct_source_agent(tmp_path, direct_source_agent_class)
    real_write = agent._write_transcript
    written_statuses = []

    def write(messages, status, usage, session, tools):
        written_statuses.append(status)
        real_write(messages, status, usage, session, tools)
        if status == "completed":
            if drift == "digest":
                probe.digest = "b" * 64
            else:
                probe.harbor["harbor_version"] = "changed"

    monkeypatch.setattr(agent, "_write_transcript", write)
    with pytest.raises(DirectPortSourceError):
        await agent.run("work", ScopedEnvironment(), context)

    assert written_statuses == ["completed", "failed"]
    assert context.metadata["direct_port_source"]["harness_source_sha256"] == "a" * 64
    assert context.metadata["direct_port_source"]["finalized"] is False
    assert _transcript(tmp_path)["status"] == "failed"
    _trajectory(tmp_path)
