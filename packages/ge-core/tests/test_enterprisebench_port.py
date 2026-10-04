import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig, TaskOS
from harbor.models.trajectories.trajectory import Trajectory

USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


CATALOG = [
    {
        "type": "function",
        "function": {
            "name": "task_tool",
            "description": "Inspect a task record.",
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer"},
                    "note": {"type": "string", "default": "default"},
                },
                "required": ["count"],
            },
        },
    }
]


def _module():
    import ge_core.benchmark_agents.enterprisebench as module

    return module


def _server(transport: str = "stdio") -> MCPServerConfig:
    if transport == "stdio":
        return MCPServerConfig(
            name="task", transport="stdio", command="python3", args=["server.py"]
        )
    return MCPServerConfig(name="task", transport=transport, url="http://task")


def _response(content: Any, usage: dict[str, int] | None = USAGE) -> dict[str, Any]:
    result: dict[str, Any] = {
        "choices": [{"message": {"role": "assistant", "content": content}}]
    }
    if usage is not None:
        result["usage"] = deepcopy(usage)
    return result


def _agent(path, **kwargs):
    values = {
        "logs_dir": path,
        "model_name": "openai/test-model",
        "mcp_servers": [_server()],
        "extra_env": {
            "OPENAI_API_KEY": "model-canary",
            "TASK_TOKEN": "task-canary",
        },
    }
    values.update(kwargs)
    return _module().EnterpriseBenchAgent(**values)


def _transcript(path):
    return json.loads((path / "transcript.json").read_text())


def _trajectory(path):
    return Trajectory.model_validate_json((path / "trajectory.json").read_text())


@pytest.fixture
def agent_run(tmp_path, monkeypatch):
    async def run(
        replies,
        *,
        catalog=CATALOG,
        results=(),
        instruction="task",
        agent_kwargs=None,
        list_error=None,
    ):
        module = _module()
        requests: list[dict[str, Any]] = []
        calls: list[tuple[str, dict[str, Any]]] = []
        lifecycle: list[tuple[str, dict[str, str]]] = []
        waits: list[float] = []
        replies = iter(replies)
        results = iter(results)
        environment = ScopedEnvironment(
            persistent_env={
                "OPENAI_API_KEY": "host-model-canary",
                "HOST_ONLY": "host-value",
            },
            os=TaskOS.LINUX,
        )

        def mark(stage):
            lifecycle.append((stage, environment._merge_env(None)))

        class Client:
            instances = 0

            def __init__(self, supplied, servers, *, timeout_sec):
                assert supplied is environment
                assert servers
                Client.instances += 1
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
                if list_error is not None:
                    raise list_error
                return deepcopy(catalog)

            async def call_tool(self, name, arguments):
                mark("call")
                calls.append((name, deepcopy(arguments)))
                value = next(
                    results,
                    {"content": [{"type": "text", "text": "tool-ok"}]},
                )
                if isinstance(value, BaseException):
                    raise value
                return deepcopy(value)

        async def completion(**kwargs):
            requests.append(deepcopy(kwargs))
            assert kwargs["api_key"] == "model-canary"
            value = next(replies)
            if value == "WAIT_FOR_OUTER_TIMEOUT":
                await asyncio.Future()
            if isinstance(value, BaseException):
                raise value
            return deepcopy(value)

        async def sleep(delay):
            waits.append(delay)

        monkeypatch.setattr(module, "HarborTaskTools", Client)
        monkeypatch.setattr(module.litellm, "acompletion", completion)
        monkeypatch.setattr(module.asyncio, "sleep", sleep)
        agent = _agent(tmp_path, **(agent_kwargs or {}))
        context = AgentContext(metadata={"kept": True})
        error = None
        with environment.scoped_exec_env(agent.extra_env):
            try:
                await agent.run(instruction, environment, context)
            except BaseException as caught:
                error = caught
            inside_outer = environment._merge_env(None)
        return SimpleNamespace(
            agent=agent,
            calls=calls,
            client_instances=Client.instances,
            context=context,
            environment=environment,
            error=error,
            inside_outer=inside_outer,
            lifecycle=lifecycle,
            requests=requests,
            waits=waits,
            transcript=_transcript(tmp_path),
            trajectory=_trajectory(tmp_path),
        )

    return run


@pytest.mark.parametrize(
    ("agent_kwargs", "temperature"),
    [
        ({}, 0.1),
        ({"sampling_temperature": 0.6}, 0.6),
        # The run's value beats a configured one as well as the built-in 0.1.
        (
            {
                "sampling_temperature": 0.6,
                "orchestrator_extra_args": {"temperature": 0.2},
            },
            0.6,
        ),
    ],
)
async def test_the_runs_temperature_replaces_the_built_in_one(
    agent_run, agent_kwargs, temperature
):
    """The first request carries the run's temperature, or the source 0.1 when the run
    sets none."""
    result = await agent_run(
        [
            _response('{"thought":"finish now"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ],
        agent_kwargs=agent_kwargs,
    )

    assert result.error is None
    assert result.requests[0]["temperature"] == temperature


async def test_the_runs_top_p_is_sent_beside_the_temperature(agent_run):
    """Both run fields reach the request when both are set."""
    result = await agent_run(
        [
            _response('{"thought":"finish now"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ],
        agent_kwargs={"sampling_temperature": 0.6, "sampling_top_p": 0.95},
    )

    assert result.requests[0]["temperature"] == 0.6
    assert result.requests[0]["top_p"] == 0.95


async def test_distinct_prompts_replay_thought_and_observation(agent_run):
    result = await agent_run(
        [
            _response('{"thought":"inspect first"}'),
            _response('{"action":"task_tool","action_input":{"count":"7"}}'),
            _response('<think>hidden</think>{"thought":"finish now"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ],
        results=({"isError": False, "content": [{"type": "text", "text": "seven"}]},),
        agent_kwargs={
            "system_prompt": "Local safety policy.",
            "orchestrator_extra_args": {"temperature": 0.2, "max_tokens": 4096},
        },
    )

    assert result.error is None
    assert result.client_instances == 1
    assert result.calls == [("task_tool", {"count": 7, "note": "default"})]
    assert len(result.requests) == 4
    first, action, next_think, final = result.requests
    assert first["temperature"] == 0.2 and first["max_tokens"] == 4096
    assert first["num_retries"] == 0 and first["timeout"] == 600
    assert "response_format" not in first and "tools" not in first
    assert first["messages"][0]["content"].startswith(
        "Local safety policy.\n\nYou are a ReAct reasoning agent."
    )
    assert first["messages"][1] == {"role": "user", "content": "task"}
    assert "Current Query: task" in first["messages"][-1]["content"]
    assert action["messages"][-2] == {
        "role": "assistant",
        "content": "Thought: inspect first",
    }
    assert "select and execute" in action["messages"][-1]["content"]
    assert next_think["messages"][-3:] == [
        {
            "role": "assistant",
            "content": (
                'Action: Using task_tool with args: {"count": 7, "note": "default"}'
            ),
        },
        {
            "role": "user",
            "content": "Observation: Tool 'task_tool' returned: "
            '{"isError": false, "content": [{"type": "text", "text": "seven"}]}',
        },
        next_think["messages"][-1],
    ]
    assert next_think["messages"][-4] == {
        "role": "assistant",
        "content": "Thought: inspect first",
    }
    assert final["messages"][-2] == {
        "role": "assistant",
        "content": "Thought: finish now",
    }
    for request in result.requests[1:]:
        replay = request["messages"][:-1]
        assert (
            sum("Current Query:" in message.get("content", "") for message in replay)
            == 0
        )
    assert result.transcript["status"] == "completed"
    assert result.trajectory.extra["status"] == "completed"


async def test_cancelled_phase_is_not_retried_and_cleanup_stays_scoped(agent_run):
    result = await agent_run([asyncio.CancelledError("stop")])

    assert isinstance(result.error, asyncio.CancelledError)
    assert len(result.requests) == 1 and result.waits == []
    assert [stage for stage, _ in result.lifecycle] == [
        "construct",
        "enter",
        "list",
        "exit",
        "cleanup",
    ]
    expected_task_env = {
        "OPENAI_API_KEY": "",
        "TASK_TOKEN": "task-canary",
        "HOST_ONLY": "host-value",
    }
    assert all(env == expected_task_env for _, env in result.lifecycle)
    assert result.inside_outer["OPENAI_API_KEY"] == "model-canary"
    assert result.environment._merge_env(None)["OPENAI_API_KEY"] == "host-model-canary"
    assert result.transcript["status"] == "cancelled"


def test_tool_schemas_preserve_json_schema_semantics():
    from ge_core.benchmark_agents.enterprisebench_policy import EnterpriseToolSchemas

    catalog = [
        {
            "type": "function",
            "function": {
                "name": "rich_tool",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "nullable": {"type": ["string", "null"]},
                        "amount": {"type": "number"},
                        "state": {"type": "string", "enum": ["open", "closed"]},
                        "items": {"type": "array", "items": {"type": "integer"}},
                        "payload": {
                            "type": "object",
                            "properties": {"id": {"type": "integer"}},
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                        "_id": {"type": "string"},
                        "model_dump": {"type": "string"},
                        "__base__": {"type": "string"},
                        "enterprise_field_0": {"type": "string"},
                        "note": {"type": "string", "default": "default"},
                    },
                    "required": [
                        "amount",
                        "state",
                        "items",
                        "payload",
                        "_id",
                        "model_dump",
                        "__base__",
                        "enterprise_field_0",
                    ],
                    "additionalProperties": True,
                },
            },
        }
    ]
    schemas = EnterpriseToolSchemas(catalog)
    large_integer = 9_007_199_254_740_993

    validated = schemas.validate(
        "rich_tool",
        {
            "amount": large_integer,
            "state": "open",
            "items": [1, 2],
            "payload": {"id": 3},
            "_id": "reserved-one",
            "model_dump": "reserved-two",
            "__base__": "reserved-three",
            "enterprise_field_0": "alias-collision",
            "dynamic": "kept",
        },
    )

    assert validated == {
        "amount": large_integer,
        "state": "open",
        "items": [1, 2],
        "payload": {"id": 3},
        "_id": "reserved-one",
        "model_dump": "reserved-two",
        "__base__": "reserved-three",
        "enterprise_field_0": "alias-collision",
        "note": "default",
        "dynamic": "kept",
    }
    assert (
        schemas.validate(
            "rich_tool", {**validated, "nullable": None, "note": "explicit"}
        )["nullable"]
        is None
    )

    for replacement in (
        {"state": "pending"},
        {"items": ["wrong"]},
        {"payload": {}},
    ):
        with pytest.raises(ValueError, match="invalid EnterpriseBench tool arguments"):
            schemas.validate("rich_tool", {**validated, **replacement})


def test_strict_empty_schema_rejects_hallucinated_arguments():
    from ge_core.benchmark_agents.enterprisebench_policy import EnterpriseToolSchemas

    schemas = EnterpriseToolSchemas(
        [
            {
                "type": "function",
                "function": {
                    "name": "strict",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
            }
        ]
    )

    assert schemas.validate("strict", {}) == {}
    with pytest.raises(ValueError, match="invalid EnterpriseBench tool arguments"):
        schemas.validate("strict", {"unexpected": True})


async def test_final_answer_fallback_is_persisted_as_terminal_message(agent_run):
    result = await agent_run(
        [
            _response('{"thought":"done"}'),
            _response('{"name":"Final Answer","arguments":"complete"}'),
        ]
    )

    assert result.error is None
    assert result.transcript["messages"][-1] == {
        "role": "assistant",
        "content": "complete",
        "phase": "final",
    }
    assert result.trajectory.steps[-1].message == "complete"


async def test_last_allowed_tool_call_can_be_followed_by_final_answer(agent_run):
    result = await agent_run(
        [
            _response('{"thought":"call"}'),
            _response('{"action":"task_tool","action_input":{"count":1}}'),
            _response('{"thought":"done"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ],
        agent_kwargs={"agent_config_values": {"max_steps": 1}},
    )

    assert result.error is None
    assert len(result.calls) == 1


async def test_retry_counts_one_logical_model_call(agent_run):
    result = await agent_run(
        [
            ConnectionError("temporary"),
            _response('{"thought":"done"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ]
    )

    assert result.error is None
    assert result.waits == [15]
    assert result.transcript["usage"]["model_calls"] == 2
    assert result.transcript["usage"]["reported_calls"] == 2
    assert result.transcript["usage"]["complete"] is True


async def test_permanent_model_error_is_not_retried(agent_run):
    class PermanentError(RuntimeError):
        status_code = 400

    result = await agent_run([PermanentError("bad request")])

    assert isinstance(result.error, PermanentError)
    assert result.waits == []
    assert len(result.requests) == 1


async def test_tool_transport_failure_is_returned_to_policy(agent_run):
    from ge_core.benchmark_agents.task_tools import TaskToolError

    result = await agent_run(
        [
            _response('{"thought":"call"}'),
            _response('{"action":"task_tool","action_input":{"count":1}}'),
            _response('{"thought":"recover"}'),
            _response('{"action":"Final Answer","action_input":"recovered"}'),
        ],
        results=(TaskToolError("rpc failed"),),
    )

    assert result.error is None
    assert (
        "Tool execution failed: rpc failed"
        in result.requests[2]["messages"][-2]["content"]
    )


async def test_invalid_action_replays_attempt_and_explicit_failure(agent_run):
    result = await agent_run(
        [
            _response('{"thought":"call"}'),
            _response('{"action":"missing","action_input":{"value":1}}'),
            _response('{"thought":"correct"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ]
    )

    replay = result.requests[2]["messages"]
    assert any("Rejected action" in message["content"] for message in replay)
    assert any(
        "Unknown EnterpriseBench action" in message["content"] for message in replay
    )


async def test_invalid_arguments_are_replayed_for_correction(agent_run):
    result = await agent_run(
        [
            _response('{"thought":"call"}'),
            _response('{"action":"task_tool","action_input":{"count":"bad"}}'),
            _response('{"thought":"correct"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ]
    )

    replay = result.requests[2]["messages"]
    assert any('"count": "bad"' in message["content"] for message in replay)
    assert any(
        "invalid EnterpriseBench tool arguments" in message["content"]
        for message in replay
    )


def test_history_compaction_keeps_complete_messages(tmp_path, monkeypatch):
    module = _module()
    monkeypatch.setattr(module, "context_limit", lambda _: 100)
    monkeypatch.setattr(
        module,
        "count_history",
        lambda _model, messages: sum(len(message["content"]) for message in messages),
    )
    agent = _agent(tmp_path)
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "instruction"},
        {"role": "user", "content": "old:" + "x" * 80},
        {"role": "assistant", "content": "recent:" + "y" * 20},
    ]

    messages = agent._request_messages(history, "phase")

    assert messages == [
        history[0],
        history[1],
        history[3],
        {"role": "user", "content": "phase"},
    ]
    assert messages[2]["content"] == history[3]["content"]


async def test_native_evidence_is_bounded(agent_run):
    result = await agent_run(
        [
            _response('{"thought":"call"}'),
            _response('{"action":"task_tool","action_input":{"count":1}}'),
            _response('{"thought":"done"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ],
        results=({"content": [{"type": "text", "text": "x" * 70_000}]},),
    )

    requests = [
        message["native_request"]
        for message in result.transcript["messages"]
        if "native_request" in message
    ]
    assert requests and all("messages" not in request for request in requests)
    assert all("effective_messages_sha256" in request for request in requests)
    observation = next(
        message
        for message in result.transcript["messages"]
        if message.get("phase") == "observe"
    )
    assert observation["native_result"]["truncated"] is True
    assert "characters omitted" in observation["content"]


def test_tool_catalog_has_a_cumulative_prompt_bound():
    from ge_core.benchmark_agents.enterprisebench_policy import base_prompt

    catalog = deepcopy(CATALOG)
    catalog[0]["function"]["description"] = "x" * 300_000

    with pytest.raises(ValueError, match="tool catalog exceeds prompt limit"):
        base_prompt(catalog)


async def test_litellm_timeout_is_recorded_as_error(agent_run, monkeypatch):
    class ProviderTimeout(Exception):
        pass

    module = _module()
    monkeypatch.setattr(module, "LiteLLMTimeout", ProviderTimeout)
    result = await agent_run([ProviderTimeout("provider timed out")] * 5)

    assert isinstance(result.error, ProviderTimeout)
    assert result.transcript["status"] == "error"
    assert result.trajectory.extra["status"] == "error"


async def test_source_failure_writes_only_failed_artifacts(agent_run, monkeypatch):
    from ge_core.harbor.source_identity import DirectPortSourceError

    module = _module()
    real_write = module.write_port_artifacts
    written_statuses = []

    def write(*args, **kwargs):
        written_statuses.append(kwargs["status"])
        real_write(*args, **kwargs)

    def fail_finish(capture, context, *, primary_error=None):
        if primary_error is None:
            raise DirectPortSourceError("source changed")

    monkeypatch.setattr(module, "write_port_artifacts", write)
    monkeypatch.setattr(module, "finish_direct_port_source", fail_finish)
    result = await agent_run(
        [
            _response('{"thought":"done"}'),
            _response('{"action":"Final Answer","action_input":"complete"}'),
        ]
    )

    assert isinstance(result.error, DirectPortSourceError)
    assert written_statuses == ["failed"]
    assert result.transcript["status"] == "failed"
