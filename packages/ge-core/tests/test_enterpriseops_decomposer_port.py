# ruff: noqa: E501 -- Exact source prompt assertions retain upstream text.


import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

import pytest
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig, TaskOS
from harbor.models.trajectories.trajectory import Trajectory

from ge_core.benchmark_agents import enterpriseops_decomposer, enterpriseops_react
from ge_core.benchmark_agents.enterpriseops_decomposer import (
    EnterpriseOpsDecomposerAgent,
)
from ge_core.benchmark_agents.task_tools import TaskToolError

CATALOG = [
    {
        "type": "function",
        "function": {
            "name": "inspect",
            "description": "Inspect records",
            "parameters": {
                "type": "object",
                "properties": {"maybe": {"type": ["string", "null"]}},
                "required": ["maybe"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update",
            "description": "Update records",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


USAGE = {"prompt_tokens": 3, "completion_tokens": 2}


def _server(transport="stdio"):
    if transport == "stdio":
        return MCPServerConfig(name="task", transport=transport, command="serve")
    return MCPServerConfig(name="task", transport=transport, url="http://task")


def _response(content=None, *, tool_calls=None, usage=USAGE):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message}],
        **({"usage": usage} if usage is not None else {}),
    }


def _subtask(identifier, *, title=None, dependencies=None):
    return {
        "id": identifier,
        "title": title or f"Task {identifier}",
        "description": f"Do task {identifier}",
        "rationale": f"Reason {identifier}",
        "dependencies": dependencies or [],
        "required_tools": ["inspect"],
        "expected_outcome": f"Outcome {identifier}",
    }


def _plan(*subtasks):
    values = list(subtasks) or [_subtask(1)]
    return json.dumps(
        {"strategic_plan": "Do each task", "rationale": "Ordered", "subtasks": values}
    )


def _phase(request):
    content = request["messages"][-1].get("content", "")
    first_content = request["messages"][0].get("content", "")
    if first_content.startswith("You are a meta agent"):
        return "planning"
    if content.startswith("# Memory Extraction Task"):
        marker = request["messages"][1]["content"].split("**Title**: Task ", 1)[1]
        return f"extraction:{marker.splitlines()[0]}"
    marker = request["messages"][1]["content"].split("**Title**: Task ", 1)[1]
    return f"subtask:{marker.splitlines()[0]}"


def _aggregation(transcript):
    messages = transcript["messages"]
    assert messages[-1]["phase"] == "aggregation"
    return messages[-1]


@pytest.fixture
def decomposer_run(tmp_path, monkeypatch):
    async def run(
        replies,
        *,
        catalog=CATALOG,
        results=(),
        agent_kwargs=None,
        agent_setup=None,
        instruction="work",
        aggregation_failure=False,
    ):
        requests, calls, lifecycle, sleeps = [], [], [], []
        replies, results = iter(replies), iter(results)
        environment = ScopedEnvironment(os=TaskOS.LINUX)

        def mark(stage):
            lifecycle.append((stage, environment._merge_env(None)))

        class TaskTools:
            def __init__(self, supplied, servers, *, timeout_sec):
                assert supplied is environment
                assert timeout_sec > 0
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
                calls.append((name, deepcopy(arguments)))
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

        async def sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr(enterpriseops_react, "HarborTaskTools", TaskTools)
        monkeypatch.setattr(enterpriseops_decomposer.asyncio, "sleep", sleep)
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
        agent = EnterpriseOpsDecomposerAgent(**values)
        if agent_setup is not None:
            agent_setup(agent)
        if aggregation_failure:
            record_message = agent._record_message

            def fail_aggregation(transcript, message, *, phase):
                if phase == "aggregation":
                    raise RuntimeError("aggregation record failed")
                record_message(transcript, message, phase=phase)

            monkeypatch.setattr(agent, "_record_message", fail_aggregation)
        context, error = AgentContext(metadata={"kept": True}), None
        try:
            with environment.scoped_exec_env(agent.extra_env):
                await agent.run(instruction, environment, context)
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
            model_calls=len(requests),
            phases=[_phase(request) for request in requests],
            requests=requests,
            sleeps=sleeps,
            transcript=transcript,
            trajectory=trajectory,
        )

    return run


async def test_subtasks_get_fresh_histories_and_accumulated_memory(decomposer_run):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2, dependencies=[1]))),
            _response("private first-subtask summary"),
            _response('{"record_id": 7}'),
            _response("second complete"),
            _response('{"record_id": 8}'),
        ]
    )
    assert result.error is None
    assert result.phases == [
        "planning",
        "subtask:1",
        "extraction:1",
        "subtask:2",
        "extraction:2",
    ]
    executor_inputs = [
        request["messages"]
        for request, phase in zip(result.requests, result.phases, strict=True)
        if phase.startswith("subtask:")
    ]
    assert len(executor_inputs[1]) == 2
    assert '"record_id": 7' in executor_inputs[1][1]["content"]
    assert "private first-subtask summary" not in executor_inputs[1][1]["content"]
    assert result.model_calls == 5
    assert result.transcript["messages"][:2] == [
        {"role": "system", "content": "policy", "phase": "input"},
        {"role": "user", "content": "work", "phase": "input"},
    ]
    assert all(
        "tools" not in request
        for request in (result.requests[0], result.requests[2], result.requests[4])
    )
    assert result.requests[1]["tools"] == result.requests[3]["tools"]
    assert [tool["function"]["name"] for tool in result.requests[1]["tools"]] == [
        "inspect",
        "update",
    ]
    final = _aggregation(result.transcript)
    assert final["working_memory"] == {"record_id": 8}
    assert final["counters"] == {
        "planned_subtasks": 2,
        "executed_subtasks": 2,
        "successful_subtasks": 2,
        "decision_count": 2,
        "conversation_records": 2,
    }
    assert (
        final["content"]
        == "# Orchestrated Execution Summary\n\n\n## ✓ Subtask 1: Task 1\n\nprivate first-subtask summary\n\n\n## ✓ Subtask 2: Task 2\n\nsecond complete\n\n\n## Final Result\n\nsecond complete"
    )
    assert result.transcript["status"] == "completed"
    assert result.trajectory.extra["status"] == "completed"
    assert UUID(result.trajectory.session_id).hex == result.trajectory.session_id


def test_plan_parser_bounds_fanout_and_handles_wrapped_json():
    from ge_core.benchmark_agents.enterpriseops_decomposition import parse_plan

    with pytest.raises(ValueError, match="between 2 and 5"):
        parse_plan(_plan(_subtask(1)))
    with pytest.raises(ValueError, match="between 2 and 5"):
        parse_plan(_plan(*(_subtask(index) for index in range(1, 7))))

    wrapped_plan = json.loads(_plan(_subtask(1), _subtask(2)))
    wrapped_plan["subtasks"][1]["expected_outcome"] = "Outcome ``` inside"
    wrapped = f"```json\n{json.dumps(wrapped_plan)}\n```"
    strategic_plan, subtasks = parse_plan(wrapped)
    assert len(subtasks) == 2
    assert strategic_plan == "Do each task\n\nRationale: Ordered"

    trailing = _plan(_subtask(1), _subtask(2)) + "\nPlanning complete."
    assert len(parse_plan(trailing)[1]) == 2


def test_plan_without_rationale_has_no_empty_label():
    from ge_core.benchmark_agents.enterpriseops_decomposition import parse_plan

    plan = json.dumps(
        {
            "strategic_plan": "Do each task",
            "subtasks": [_subtask(1), _subtask(2)],
        }
    )

    assert parse_plan(plan)[0] == "Do each task"


async def test_planning_retries_transport_and_supplies_validation_feedback(
    decomposer_run,
):
    invalid = json.dumps(
        {"strategic_plan": "bad", "subtasks": [_subtask(1), _subtask(2)]}
    ).replace('"title": "Task 1", ', "")
    result = await decomposer_run(
        [
            TimeoutError("transient"),
            _response(invalid),
            _response(_plan(_subtask(1), _subtask(2))),
            _response("first done"),
            _response("{}"),
            _response("second done"),
            _response("{}"),
        ]
    )

    assert result.error is None
    planning_requests = [
        request
        for request, phase in zip(result.requests, result.phases, strict=True)
        if phase == "planning"
    ]
    assert len(planning_requests) == 3
    assert (
        "missing a required field" in planning_requests[-1]["messages"][-1]["content"]
    )


async def test_planning_retry_omits_tool_call_only_assistant_turn(decomposer_run):
    rejected_call = {
        "id": "planner-call",
        "type": "function",
        "function": {"name": "inspect", "arguments": "{}"},
    }
    result = await decomposer_run(
        [
            _response(None, tool_calls=[rejected_call]),
            _response(_plan(_subtask(1), _subtask(2))),
            _response("first done"),
            _response("{}"),
            _response("second done"),
            _response("{}"),
        ]
    )

    assert result.error is None
    retry_messages = result.requests[1]["messages"]
    assert all(message["role"] != "assistant" for message in retry_messages)
    assert "emitted tool calls" in retry_messages[-1]["content"]


async def test_exhausted_planning_timeout_keeps_timeout_status(decomposer_run):
    result = await decomposer_run([TimeoutError("provider down")] * 3)

    assert isinstance(result.error, TimeoutError)
    assert result.transcript["status"] == "error"
    assert result.trajectory.extra["status"] == "error"


async def test_failed_dependencies_are_skipped_but_independent_work_continues(
    decomposer_run,
):
    result = await decomposer_run(
        [
            _response(
                _plan(
                    _subtask(1),
                    _subtask(2, dependencies=[1]),
                    _subtask(3),
                )
            ),
            _response(""),
            _response("independent complete"),
            _response("{}"),
        ]
    )

    assert isinstance(result.error, RuntimeError)
    final = _aggregation(result.transcript)
    outcomes = final["subtask_outcomes"]
    assert [outcome["subtask_id"] for outcome in outcomes] == [1, 2, 3]
    assert outcomes[1]["success"] is False
    assert "failed dependencies: 1" in outcomes[1]["error"]
    assert outcomes[2]["success"] is True
    assert final["counters"]["executed_subtasks"] == 2
    assert "Execution incomplete" in final["content"]
    assert "## Final Result\n\nindependent complete" not in final["content"]


async def test_memory_extraction_failure_blocks_dependent_subtask(decomposer_run):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2, dependencies=[1]))),
            _response("first complete"),
            _response("not json"),
        ]
    )

    assert isinstance(result.error, RuntimeError)
    final = _aggregation(result.transcript)
    assert final["subtask_outcomes"][0]["success"] is False
    assert "memory extraction" in final["subtask_outcomes"][0]["error"]
    assert "failed dependencies: 1" in final["subtask_outcomes"][1]["error"]


async def test_memory_extraction_retries_transport_failure(decomposer_run):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2, dependencies=[1]))),
            _response("first complete"),
            TimeoutError("transient"),
            _response('{"record_id": 7}'),
            _response("second complete"),
            _response("{}"),
        ]
    )

    assert result.error is None
    assert result.phases.count("extraction:1") == 2
    assert result.sleeps == [1]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "1e400"])
async def test_memory_extraction_rejects_nonfinite_numbers(decomposer_run, value):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2, dependencies=[1]))),
            _response("first complete"),
            _response(f'{{"invalid": {value}}}'),
        ]
    )

    assert isinstance(result.error, RuntimeError)
    final = _aggregation(result.transcript)
    assert final["working_memory"] == {}
    assert final["subtask_outcomes"][0]["success"] is False
    assert "memory extraction" in final["subtask_outcomes"][0]["error"]


async def test_extraction_request_does_not_duplicate_tool_results(decomposer_run):
    tool_call = {
        "id": "inspect-1",
        "type": "function",
        "function": {"name": "inspect", "arguments": "{}"},
    }
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2))),
            _response(None, tool_calls=[tool_call]),
            _response("first complete"),
            _response("{}"),
            _response("second complete"),
            _response("{}"),
        ],
        results=[{"content": [{"type": "text", "text": "unique-result-marker"}]}],
    )

    extraction = next(
        request
        for request, phase in zip(result.requests, result.phases, strict=True)
        if phase == "extraction:1"
    )
    assert json.dumps(extraction["messages"]).count("unique-result-marker") == 1


async def test_interrupted_plan_does_not_promote_partial_summary(decomposer_run):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2))),
            _response("first complete"),
            _response("{}"),
            asyncio.CancelledError(),
        ]
    )

    assert isinstance(result.error, asyncio.CancelledError)
    final = _aggregation(result.transcript)
    assert "Execution incomplete" in final["content"]
    assert "## Final Result\n\nfirst complete" not in final["content"]


async def test_memory_extraction_cancellation_records_incomplete_outcome(
    decomposer_run,
):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2))),
            _response("first complete"),
            asyncio.CancelledError(),
        ]
    )

    assert isinstance(result.error, asyncio.CancelledError)
    final = _aggregation(result.transcript)
    assert final["counters"]["executed_subtasks"] == 1
    assert final["subtask_outcomes"][0]["success"] is False
    assert "memory extraction cancelled" in final["subtask_outcomes"][0]["error"]
    assert "Execution incomplete" in final["content"]


async def test_executor_timeout_is_recorded_and_propagated(decomposer_run):
    result = await decomposer_run(
        [
            _response(_plan(_subtask(1), _subtask(2))),
            TimeoutError("executor unavailable"),
            TimeoutError("executor unavailable"),
            TimeoutError("executor unavailable"),
        ]
    )

    assert isinstance(result.error, TimeoutError)
    assert result.transcript["status"] == "error"
    final = _aggregation(result.transcript)
    assert final["subtask_outcomes"][0]["success"] is False
    assert "executor unavailable" in final["subtask_outcomes"][0]["error"]


async def test_task_tool_error_is_recorded_before_propagation(decomposer_run):
    async def fail_execution(*args, audit, **kwargs):
        audit.decision_count += 1
        raise TaskToolError("MCP transport failed")

    result = await decomposer_run(
        [_response(_plan(_subtask(1), _subtask(2)))],
        agent_setup=lambda agent: setattr(agent, "_execute_history", fail_execution),
    )

    assert isinstance(result.error, TaskToolError)
    final = _aggregation(result.transcript)
    assert final["subtask_outcomes"][0]["success"] is False
    assert "MCP transport failed" in final["subtask_outcomes"][0]["error"]
    assert final["counters"]["executed_subtasks"] == 1


def test_action_summary_marks_mcp_error_results():
    summary = EnterpriseOpsDecomposerAgent._action_summary(
        [
            {
                "name": "inspect",
                "result": {"isError": True, "content": [{"type": "text"}]},
            }
        ]
    )

    assert "✗ Error" in summary


def test_action_summary_marks_synthesized_tool_errors():
    summary = EnterpriseOpsDecomposerAgent._action_summary(
        [
            {
                "name": "inspect",
                "result": {"type": "tool_error", "error": "result too large"},
            }
        ]
    )

    assert "✗ Error" in summary
