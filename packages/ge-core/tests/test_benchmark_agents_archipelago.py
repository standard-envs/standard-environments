import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.benchmark_agents import archipelago_runner
from ge_core.benchmark_agents.archipelago import (
    ArchipelagoLoopAgent,
    ArchipelagoResponsesAgent,
    native_to_atif,
)
from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "user", "content": "task"}],
        [{"role": "system", "content": "instructions"}],
    ],
)
async def test_completed_loop_without_terminal_assistant_answer_is_incomplete(
    tmp_path, monkeypatch, messages
):
    class Output:
        def model_dump_json(self):
            return json.dumps(
                {"status": "completed", "messages": messages, "usage": {}}
            )

    async def run(_payload):
        return Output()

    models = ModuleType("runner.agents.models")
    models.AgentRunInput = SimpleNamespace(model_validate=lambda payload: payload)
    loguru = ModuleType("loguru")
    loguru.logger = SimpleNamespace(
        remove=lambda: None, add=lambda *_args, **_kwargs: None
    )
    implementation = ModuleType("runner.agents.loop_agent.main")
    implementation.run = run
    implementation.generate_response = object()
    monkeypatch.setitem(sys.modules, "runner.agents.models", models)
    monkeypatch.setitem(sys.modules, "loguru", loguru)
    monkeypatch.setitem(sys.modules, "runner.agents.loop_agent.main", implementation)
    monkeypatch.setattr(archipelago_runner.os, "getpgrp", lambda: 1)
    monkeypatch.setattr(archipelago_runner.os, "getpid", lambda: 1)
    input_path = tmp_path / "input.json"
    input_path.write_text(
        json.dumps(
            {
                "initial_messages": [{"role": "user", "content": "task"}],
                "orchestrator_model": "openai/model",
            }
        )
    )

    exit_code = await archipelago_runner.execute(
        SimpleNamespace(
            output_dir=str(tmp_path),
            input=str(input_path),
            timeout=5,
            variant="loop_agent",
        )
    )

    native = json.loads((tmp_path / "native.json").read_text())
    assert exit_code == 1
    assert native["runtime_status"] == "incomplete", native


def test_conversion_keeps_tool_results_with_their_calls():
    native = {
        "status": "completed",
        "messages": [
            {"role": "user", "content": "Do the task"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "a", "function": {"name": "read", "arguments": '{"x": 1}'}},
                    {
                        "id": "b",
                        "function": {"name": "write", "arguments": "malformed"},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "b", "content": "failed"},
            {"role": "tool", "tool_call_id": "a", "content": "value"},
            {"role": "assistant", "content": "done"},
        ],
    }
    trajectory = Trajectory.model_validate(
        native_to_atif(native, "test", "model", "session")
    )
    assert len(trajectory.steps) == 3
    assert [r.source_call_id for r in trajectory.steps[1].observation.results] == [
        "b",
        "a",
    ]
    assert trajectory.steps[1].tool_calls[1].extra["raw_arguments"] == "malformed"


def test_gateway_requires_one_streamable_http_endpoint(tmp_path):
    agent = ArchipelagoLoopAgent(logs_dir=tmp_path, model_name="openai/model")
    with pytest.raises(ValueError, match="streamable-http"):
        agent.build_input("task")
    agent.mcp_servers = [
        MCPServerConfig(
            name="gateway", transport="streamable-http", url="http://gateway/mcp"
        )
    ]
    assert agent.build_input("task")["mcp_gateway_url"] == "http://gateway/mcp"
    agent.mcp_servers.append(agent.mcp_servers[0])
    with pytest.raises(ValueError, match="exactly one"):
        agent.build_input("task")


def test_single_request_accepts_no_gateway_and_preserves_config(tmp_path):
    agent = ArchipelagoResponsesAgent(
        logs_dir=tmp_path,
        model_name="openai/model",
        agent_config_values={"max_steps": 7},
        system_prompt="System",
    )
    payload = agent.build_input("Task")
    assert payload["initial_messages"] == [
        {"role": "system", "content": "System"},
        {"role": "user", "content": "Task"},
    ]
    assert payload["agent_config_values"] == {"max_steps": 7}
    assert payload["mcp_gateway_url"] is None


def test_answer_delivery_requires_an_explicit_absolute_file_path(tmp_path):
    default = ArchipelagoResponsesAgent(logs_dir=tmp_path, model_name="openai/model")
    assert default.build_input("task").get("final_answer_path") is None
    agent = ArchipelagoResponsesAgent(
        logs_dir=tmp_path, model_name="openai/model", final_answer_path="/app/answer.md"
    )
    assert agent.build_input("task")["final_answer_path"] == "/app/answer.md"
    for invalid in ("", "answer.md", "/", "/app/../answer.md", True, 12):
        with pytest.raises(ValueError, match="final_answer_path"):
            ArchipelagoResponsesAgent(
                logs_dir=tmp_path, model_name="openai/model", final_answer_path=invalid
            )


def test_runtime_uses_only_explicit_trial_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-host-key")
    agent = ArchipelagoResponsesAgent(
        logs_dir=tmp_path,
        model_name="openai/model",
        extra_env={
            "OPENAI_API_KEY": "trial-key",
            "OPENAI_API_BASE": "http://proxy/v1",
            "AWS_SECRET_ACCESS_KEY": "unrelated",
        },
    )
    runtime = agent._runtime_env()
    assert runtime["ANTHROPIC_API_KEY"] == ""
    assert "AWS_SECRET_ACCESS_KEY" not in runtime
    assert runtime["LITELLM_PROXY_API_KEY"] == "trial-key"
    assert runtime["LITELLM_PROXY_API_BASE"] == "http://proxy/v1"


def test_recovery_is_explicit_and_rejects_incompatible_native_budgets(tmp_path):
    agent = ArchipelagoLoopAgent(
        logs_dir=tmp_path,
        model_name="openai/model",
        mcp_gateway_url="http://gateway/mcp",
        tool_call_recovery=True,
    )
    assert agent.build_input("task")["tool_call_recovery"] is True
    with pytest.raises(ValueError, match="budget"):
        ArchipelagoLoopAgent(
            logs_dir=tmp_path,
            model_name="openai/model",
            tool_call_recovery=True,
            agent_config_values={"token_budget": 100},
        )
    with pytest.raises(ValueError, match="Loop"):
        ArchipelagoResponsesAgent(
            logs_dir=tmp_path, model_name="openai/model", tool_call_recovery=True
        )


@pytest.mark.asyncio
async def test_discarded_model_usage_is_counted_and_recovery_is_visible(tmp_path):
    agent = ArchipelagoLoopAgent(
        logs_dir=tmp_path,
        model_name="openai/model",
        mcp_gateway_url="http://gateway/mcp",
        tool_call_recovery=True,
    )
    native = {
        "status": "completed",
        "messages": [{"role": "assistant", "content": "done"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 8, "cached_tokens": 5},
        "recovery": {
            "policy": "regenerate-invalid-tool-calls-v1",
            "discarded_responses": [{"message": {}}],
            "discarded_usage": {
                "prompt_tokens": 10,
                "completion_tokens": 4,
                "cached_tokens": 3,
            },
        },
    }
    context = AgentContext()
    await agent.run("task", Environment(native), context)
    assert context.n_input_tokens == 30
    assert context.n_output_tokens == 12
    assert context.n_cache_tokens == 8
    assert context.metadata["recovery"]["policy"] == "regenerate-invalid-tool-calls-v1"
    assert (
        json.loads((tmp_path / "native.json").read_text())["usage"]["prompt_tokens"]
        == 20
    )
    assert (
        json.loads((tmp_path / "trajectory.json").read_text())["extra"]["recovery"][
            "discarded_response_count"
        ]
        == 1
    )


class Environment:
    def __init__(self, native=None, cancel=False):
        self.native = native
        self.cancel = cancel
        self.commands = []
        self.uploads = {}

    async def exec(self, command, **kwargs):
        self.commands.append((command, kwargs))
        if " --input " in command and self.cancel:
            raise asyncio.CancelledError
        return SimpleNamespace(return_code=0, stdout="", stderr="")

    async def upload_file(self, source_path, target_path):
        self.uploads[target_path] = Path(source_path).read_text()

    async def download_file(self, source_path, target_path):
        if source_path.endswith("native.json") and self.native:
            Path(target_path).write_text(json.dumps(self.native))
        else:
            raise FileNotFoundError(source_path)


@pytest.mark.asyncio
async def test_failed_native_status_is_not_success_and_keeps_usage(tmp_path):
    agent = ArchipelagoResponsesAgent(logs_dir=tmp_path, model_name="openai/model")
    environment = Environment(
        {
            "status": "failed",
            "messages": [{"role": "user", "content": "task"}],
            "usage": {"prompt_tokens": 23, "completion_tokens": 5},
        }
    )
    context = AgentContext()
    with pytest.raises(RuntimeError, match="failed"):
        await agent.run("task", environment, context)
    assert context.n_input_tokens == 23
    assert context.n_output_tokens == 5
    assert (tmp_path / "trajectory.json").exists()


@pytest.mark.asyncio
async def test_incomplete_runtime_is_not_success_and_preserves_native_status(tmp_path):
    agent = ArchipelagoLoopAgent(
        logs_dir=tmp_path,
        model_name="openai/model",
        mcp_gateway_url="http://gateway/mcp",
    )
    environment = Environment(
        {
            "status": "completed",
            "runtime_status": "incomplete",
            "messages": [{"role": "assistant", "content": None}],
            "usage": {"prompt_tokens": 23, "completion_tokens": 5},
        }
    )
    context = AgentContext()
    with pytest.raises(RuntimeError, match="incomplete"):
        await agent.run("task", environment, context)
    assert context.n_input_tokens == 23
    assert context.metadata["native_status"] == "completed"
    assert context.metadata["runtime_status"] == "incomplete"
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert trajectory["extra"]["native_status"] == "completed"
    assert trajectory["extra"]["runtime_status"] == "incomplete"


@pytest.mark.asyncio
async def test_delivery_error_reaches_harbor_with_native_usage_and_audit(tmp_path):
    agent = ArchipelagoResponsesAgent(
        logs_dir=tmp_path, model_name="openai/model", final_answer_path="/app/answer.md"
    )
    delivery = {"path": "/app/answer.md", "error_type": "PermissionError"}
    context = AgentContext()
    with pytest.raises(RuntimeError, match="delivery failed"):
        await agent.run(
            "task",
            Environment(
                {
                    "status": "completed",
                    "runtime_status": "delivery_error",
                    "messages": [{"role": "assistant", "content": "answer"}],
                    "usage": {"prompt_tokens": 23, "completion_tokens": 5},
                    "answer_delivery": delivery,
                }
            ),
            context,
        )
    assert context.n_input_tokens == 23
    assert context.metadata["native_status"] == "completed"
    assert context.metadata["answer_delivery"] == delivery
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert trajectory["extra"]["answer_delivery"] == delivery


@pytest.mark.asyncio
async def test_cancellation_stops_remote_run_and_does_not_swallow_cancel(tmp_path):
    agent = ArchipelagoResponsesAgent(
        logs_dir=tmp_path,
        model_name="openai/model",
        extra_env={"OPENAI_API_KEY": "sk-test-private-credential"},
    )
    environment = Environment(cancel=True)
    context = AgentContext()
    with pytest.raises(asyncio.CancelledError):
        await agent.run("task", environment, context)
    assert context.metadata["model_api_operation"] == "responses"
    assert context.metadata["native_source_sha256"] == custom_agent_source_sha256(
        custom_agent_binding(agent.name())
    )
    assert any(" --cancel " in command for command, _ in environment.commands)
    assert all(
        "sk-test-private-credential" not in text
        for text in environment.uploads.values()
    )
    assert all(
        "sk-test-private-credential" not in command
        for command, _ in environment.commands
    )
