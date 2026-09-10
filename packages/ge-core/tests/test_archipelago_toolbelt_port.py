import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import litellm
import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig, TaskOS
from harbor.models.trajectories.trajectory import Trajectory

CATALOG = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read data",
            "parameters": {"type": "object"},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write data",
            "parameters": {"type": "object"},
        },
    },
]


def call(call_id="c1", name="read", arguments="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def answer(call_id="final", answer="done", status="completed"):
    arguments = json.dumps({"answer": answer, "status": status})
    return call(call_id, "final_answer", arguments)


def mcp_server():
    return MCPServerConfig(name="task", transport="stdio", command="serve")


def transcript(path):
    return json.loads((path / "transcript.json").read_text())


def trajectory(path):
    return Trajectory.model_validate_json((path / "trajectory.json").read_text())


@pytest.fixture
def toolbelt_run(tmp_path, monkeypatch):
    from ge_core.benchmark_agents import archipelago_toolbelt
    from ge_core.benchmark_agents.archipelago_toolbelt import (
        ArchipelagoReActToolbeltAgent,
    )

    async def run(
        replies,
        *,
        catalog=CATALOG,
        results=None,
        agent_kwargs=None,
        context=None,
        event_log=None,
        instruction="work",
        on_model=None,
        persistent_env=None,
    ):
        requests = []
        domain_calls = []
        lifecycle = []
        result_values = iter(results or [])
        environment = ScopedEnvironment(
            persistent_env=persistent_env or {}, os=TaskOS.LINUX
        )

        class TaskTools:
            def __init__(self, supplied_environment, servers, *, timeout_sec):
                assert supplied_environment is environment
                assert servers == [mcp_server()]
                lifecycle.append(
                    ("construct", environment._merge_env({"OPENAI_API_KEY": "x"}))
                )
                if event_log is not None:
                    assert context.metadata["direct_port_source"]["finalized"] is False
                    event_log.append("mcp-construct")

            async def __aenter__(self):
                lifecycle.append(("enter", environment._merge_env(None)))
                if event_log is not None:
                    event_log.append("mcp-enter")
                return self

            async def __aexit__(self, *args):
                lifecycle.append(("exit", environment._merge_env(None)))

                async def cleanup():
                    lifecycle.append(("cleanup", environment._merge_env(None)))

                await asyncio.create_task(cleanup())
                if event_log is not None:
                    event_log.append("mcp-exit")

            async def list_tools(self):
                lifecycle.append(("list", environment._merge_env(None)))
                if event_log is not None:
                    event_log.append("discovery")
                if isinstance(catalog, BaseException):
                    raise catalog
                return deepcopy(catalog)

            async def call_tool(self, name, arguments):
                lifecycle.append(("call", environment._merge_env(None)))
                domain_calls.append((name, arguments))
                try:
                    value = next(result_values)
                except StopIteration:
                    value = {"content": [{"type": "text", "text": f"{name}-ok"}]}
                if isinstance(value, BaseException):
                    raise value
                return value

        reply_values = iter(replies)

        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            if event_log is not None:
                event_log.append("model")
            if on_model is not None:
                on_model()
            value = next(reply_values)
            if isinstance(value, BaseException):
                raise value
            if isinstance(value, list):
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": deepcopy(value),
                }
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                model_dump=lambda **_: deepcopy(message)
                            )
                        )
                    ],
                    usage=None,
                )
            return value

        monkeypatch.setattr(archipelago_toolbelt, "HarborTaskTools", TaskTools)
        monkeypatch.setattr(litellm, "acompletion", completion)
        configured = {
            "logs_dir": tmp_path,
            "model_name": "openai/test-model",
            "mcp_servers": [mcp_server()],
            "extra_env": {
                "OPENAI_API_KEY": "model-canary",
                "TASK_SERVICE_TOKEN": "task-canary",
            },
        }
        configured.update(agent_kwargs or {})
        agent = ArchipelagoReActToolbeltAgent(**configured)
        context = context if context is not None else AgentContext()
        run_error = None
        try:
            with environment.scoped_exec_env(agent.extra_env):
                await agent.run(instruction, environment, context)
        except BaseException as error:
            run_error = error
        second_ids = []
        if len(requests) > 1:
            second_ids = [
                message["tool_call_id"]
                for message in requests[1]["messages"]
                if message.get("role") == "tool"
            ]
        return SimpleNamespace(
            agent=agent,
            context=context,
            domain_calls=domain_calls,
            environment=environment,
            error=run_error,
            lifecycle=lifecycle,
            requests=requests,
            second_request_tool_result_ids=second_ids,
            transcript=(
                transcript(tmp_path)
                if (tmp_path / "transcript.json").exists()
                else None
            ),
            trajectory=(
                trajectory(tmp_path)
                if (tmp_path / "trajectory.json").exists()
                else None
            ),
        )

    return run


async def test_queued_action_then_add_executes_after_meta(toolbelt_run):
    result = await toolbelt_run(
        [
            [
                call("r1", "read", "{}"),
                call("m1", "toolbelt_add_tool", '{"tool_name":"read"}'),
            ],
            [answer("f1")],
        ]
    )
    assert result.error is None
    assert result.domain_calls == [("read", {})]
    assert result.second_request_tool_result_ids == ["m1", "r1"]


async def test_final_stops_scan_and_records_each_skipped_sibling(toolbelt_run):
    result = await toolbelt_run(
        [
            [
                call("m0", "toolbelt_add_tool", '{"tool_name":"read"}'),
                call("r1", "read"),
                answer("f1"),
                call("m2", "toolbelt_add_tool", '{"tool_name":"write"}'),
                call("w1", "write"),
            ]
        ]
    )
    assert result.error is None
    assert result.domain_calls == []
    tool_messages = [
        message
        for message in result.transcript["messages"]
        if message.get("role") == "tool"
    ]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "m0",
        "f1",
        "r1",
        "m2",
        "w1",
    ]
    assert all("skipped" in message["content"].lower() for message in tool_messages[2:])
