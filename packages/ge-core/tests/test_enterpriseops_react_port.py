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
    assert result.requests[0]["tools"][0]["function"]["parameters"]["required"] == [
        "maybe"
    ]
    assert catalog == CATALOG
    observed = result.requests[1]["messages"][-3:]
    assert observed[0]["reasoning_details"][0]["text"] == "why"
    assert observed[0]["reasoning_content"] == "because"
    assert json.loads(observed[1]["content"]) == raw
    assert [message["tool_call_id"] for message in observed[1:]] == ["one", "two"]
    assert result.trajectory.extra["status"] == "completed"
    recorded_parameters = result.trajectory.agent.tool_definitions[0]["function"][
        "parameters"
    ]
    assert (
        recorded_parameters == result.requests[0]["tools"][0]["function"]["parameters"]
    )
    assert recorded_parameters["properties"]["maybe"]["type"] == "string"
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


async def test_successful_retry_preserves_usage_totals(agent_run):
    result = await agent_run(
        [
            TimeoutError("try again"),
            _response({"role": "assistant", "content": "done"}, USAGE),
        ]
    )

    assert result.error is None
    assert (result.context.n_input_tokens, result.context.n_output_tokens) == (3, 2)
    assert result.transcript["usage"]["complete"] is True


async def test_litellm_timeout_is_recorded_as_error(agent_run, monkeypatch):
    class ProviderTimeout(Exception):
        pass

    monkeypatch.setattr(enterpriseops_react, "LiteLLMTimeout", ProviderTimeout)
    result = await agent_run([ProviderTimeout("provider timed out")] * 3)

    assert isinstance(result.error, ProviderTimeout)
    assert result.transcript["status"] == "error"
    assert result.trajectory.extra["status"] == "error"


async def test_source_failure_writes_only_failed_artifacts(agent_run, monkeypatch):
    from ge_core.harbor.source_identity import DirectPortSourceError

    real_write = enterpriseops_react.write_port_artifacts
    written_statuses = []

    def write(*args, **kwargs):
        written_statuses.append(kwargs["status"])
        real_write(*args, **kwargs)

    def fail_finish(capture, context, *, primary_error=None):
        if primary_error is None:
            raise DirectPortSourceError("source changed")

    monkeypatch.setattr(enterpriseops_react, "write_port_artifacts", write)
    monkeypatch.setattr(enterpriseops_react, "finish_direct_port_source", fail_finish)
    result = await agent_run(
        [_response({"role": "assistant", "content": "done"}, USAGE)]
    )

    assert isinstance(result.error, DirectPortSourceError)
    assert written_statuses == ["failed"]
    assert result.transcript["status"] == "failed"


async def test_artifact_failure_preserves_successful_source_finalization(
    agent_run, monkeypatch
):
    real_write = enterpriseops_react.write_port_artifacts
    finish_errors = []

    def finish(capture, context, *, primary_error=None):
        finish_errors.append(primary_error)
        context.metadata = {
            **(context.metadata or {}),
            "direct_port_source": {"finalized": primary_error is None},
        }

    def write(*args, **kwargs):
        real_write(*args, **kwargs)
        raise RuntimeError("artifact write failed")

    monkeypatch.setattr(enterpriseops_react, "finish_direct_port_source", finish)
    monkeypatch.setattr(enterpriseops_react, "write_port_artifacts", write)
    result = await agent_run(
        [_response({"role": "assistant", "content": "done"}, USAGE)]
    )

    assert isinstance(result.error, RuntimeError)
    assert str(result.error) == "artifact write failed"
    assert finish_errors == [None]
    assert result.context.metadata["direct_port_source"]["finalized"] is True


async def test_provider_message_role_is_forced_to_assistant(agent_run):
    result = await agent_run([_response({"role": "system", "content": "done"}, USAGE)])

    assert result.error is None
    assert result.transcript["messages"][-1]["role"] == "assistant"
    assert result.trajectory.steps[-1].source == "agent"


async def test_tool_transport_failure_becomes_recoverable_observation(agent_run):
    from ge_core.benchmark_agents.task_tools import TaskToolError

    result = await agent_run(
        [
            _response(
                {"role": "assistant", "content": None, "tool_calls": [_call()]},
                USAGE,
            ),
            _response({"role": "assistant", "content": "done"}, USAGE),
        ],
        results=[TaskToolError("transport failed safely")],
    )

    assert result.error is None
    observation = json.loads(result.requests[1]["messages"][-1]["content"])
    assert observation == {
        "type": "tool_error",
        "error": "Tool execution failed: transport failed safely",
    }


@pytest.mark.parametrize("arguments", ['{"amount":NaN}', {"amount": float("inf")}])
async def test_nonfinite_tool_arguments_are_rejected(agent_run, arguments):
    result = await agent_run(
        [
            _response(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call(arguments=arguments)],
                },
                USAGE,
            ),
            _response({"role": "assistant", "content": "done"}, USAGE),
        ]
    )

    assert result.error is None
    assert result.calls == []
    observation = json.loads(result.requests[1]["messages"][-1]["content"])
    assert observation == {
        "type": "tool_error",
        "error": "Tool arguments must be a valid JSON object",
    }


async def test_tool_calls_are_bounded_independently_of_model_iterations(agent_run):
    result = await agent_run(
        [
            _response(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call("one"), _call("two")],
                },
                USAGE,
            )
        ],
        agent_kwargs={"agent_config_values": {"max_iterations": 1}},
    )

    assert isinstance(result.error, RuntimeError)
    assert "tool-call limit" in str(result.error)
    assert result.calls == []


@pytest.mark.parametrize(
    "calls",
    [
        [_call("one"), {"id": "two", "type": "function"}],
        [_call("same"), _call("same")],
    ],
)
async def test_tool_call_batch_is_validated_before_any_execution(agent_run, calls):
    result = await agent_run(
        [_response({"role": "assistant", "content": None, "tool_calls": calls}, USAGE)]
    )

    assert isinstance(result.error, RuntimeError)
    assert result.calls == []


async def test_oversized_tool_result_becomes_bounded_observation(
    agent_run, monkeypatch, tmp_path
):
    oversized_text = "sensitive-result" * 10
    monkeypatch.setattr(enterpriseops_react, "MAX_TOOL_RESULT_BYTES", 32)
    result = await agent_run(
        [
            _response(
                {"role": "assistant", "content": None, "tool_calls": [_call()]},
                USAGE,
            ),
            _response({"role": "assistant", "content": "done"}, USAGE),
        ],
        results=[{"content": [{"type": "text", "text": oversized_text}]}],
    )

    assert result.error is None
    assert result.calls == [("inspect", {})]
    observation = json.loads(result.requests[1]["messages"][-1]["content"])
    assert observation["type"] == "tool_error"
    assert "exceeded the 32-byte limit" in observation["error"]
    assert oversized_text not in (tmp_path / "transcript.json").read_text()


async def test_exhausted_tool_result_budget_skips_further_task_calls(
    agent_run, monkeypatch
):
    monkeypatch.setattr(enterpriseops_react, "MAX_TOOL_RESULT_BYTES", 2)
    monkeypatch.setattr(enterpriseops_react, "MAX_RETAINED_TOOL_RESULT_BYTES", 2)
    result = await agent_run(
        [
            _response(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call("one"), _call("two")],
                },
                USAGE,
            ),
            _response({"role": "assistant", "content": "done"}, USAGE),
        ],
        results=[{}],
    )

    assert result.error is None
    assert result.calls == [("inspect", {})]
    observations = result.requests[1]["messages"][-2:]
    assert json.loads(observations[0]["content"]) == {}
    assert "budget is exhausted" in json.loads(observations[1]["content"])["error"]


def test_schema_all_of_preserves_constraints_and_deduplicates_required():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "allOf": [
                {
                    "type": "object",
                    "properties": {"id": {"type": "string", "minLength": 2}},
                    "required": ["id"],
                },
                {
                    "type": "object",
                    "properties": {"id": {"maxLength": 3, "pattern": "^[a-z]+$"}},
                    "required": ["id"],
                },
            ]
        }
    )

    assert cleaned["required"] == ["id"]
    assert cleaned["properties"]["id"] == {
        "type": "string",
        "minLength": 2,
        "maxLength": 3,
        "pattern": "^[a-z]+$",
    }


def test_schema_keeps_closed_all_of_members_scoped():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "allOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"a": {"type": "string"}},
                },
                {
                    "type": "object",
                    "properties": {"b": {"type": "string"}},
                    "required": ["b"],
                },
            ]
        }
    )

    assert cleaned["type"] == "object"
    assert cleaned["allOf"][0]["additionalProperties"] is False
    assert set(cleaned["allOf"][0]["properties"]) == {"a"}
    assert set(cleaned["allOf"][1]["properties"]) == {"b"}


def test_schema_keeps_schema_valued_additional_properties_scoped():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "allOf": [
                {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "properties": {"a": {"type": "string"}},
                },
                {
                    "type": "object",
                    "properties": {"b": {"type": "integer"}},
                },
            ]
        }
    )

    assert cleaned["allOf"][0]["additionalProperties"] == {"type": "string"}
    assert set(cleaned["allOf"][0]["properties"]) == {"a"}
    assert set(cleaned["allOf"][1]["properties"]) == {"b"}


def test_schema_keeps_unevaluated_properties_all_of_member_scoped():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "allOf": [
                {
                    "type": "object",
                    "unevaluatedProperties": False,
                    "properties": {"a": {"type": "string"}},
                },
                {
                    "type": "object",
                    "properties": {"b": {"type": "string"}},
                    "required": ["b"],
                },
            ]
        }
    )

    assert cleaned["allOf"][0]["unevaluatedProperties"] is False
    assert set(cleaned["allOf"][0]["properties"]) == {"a"}
    assert set(cleaned["allOf"][1]["properties"]) == {"b"}


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        (True, {"type": "string"}, {"type": "string"}),
        ({"type": "string"}, False, False),
    ],
)
def test_schema_intersects_boolean_property_schemas(left, right, expected):
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "allOf": [
                {"type": "object", "properties": {"value": left}},
                {"type": "object", "properties": {"value": right}},
            ]
        }
    )

    assert cleaned["properties"]["value"] == expected


def test_schema_keeps_closed_property_intersections_in_separate_branches():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    closed = {"type": "object", "additionalProperties": False}
    extended = {
        "type": "object",
        "properties": {"b": {"type": "string"}},
        "required": ["b"],
    }
    cleaned = clean_schema(
        {
            "allOf": [
                {"type": "object", "properties": {"x": closed}},
                {"type": "object", "properties": {"x": extended}},
            ]
        }
    )

    assert cleaned["properties"]["x"] == {"allOf": [closed, extended]}


def test_schema_keeps_conditional_property_intersections_in_separate_branches():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    condition = {"if": {"const": "a"}}
    effect = {"then": False}
    cleaned = clean_schema(
        {
            "allOf": [
                {"type": "object", "properties": {"x": condition}},
                {"type": "object", "properties": {"x": effect}},
            ]
        }
    )

    assert cleaned["properties"]["x"] == {"allOf": [condition, effect]}


def test_schema_keeps_conditional_keywords_in_one_all_of_branch():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    second_condition = {"properties": {"mode": {"const": "second"}}}
    second_effect = {"required": ["second_value"]}
    cleaned = clean_schema(
        {
            "allOf": [
                {
                    "type": "object",
                    "if": {"properties": {"mode": {"const": "first"}}},
                    "then": {"required": ["first_value"]},
                },
                {
                    "type": "object",
                    "if": second_condition,
                    "then": second_effect,
                },
            ]
        }
    )

    assert any(
        member.get("if") == second_condition and member.get("then") == second_effect
        for member in cleaned["allOf"]
    )


def test_schema_keeps_separate_conditional_keywords_in_separate_all_of_branches():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    condition = {"properties": {"mode": {"const": "special"}}}
    effect = {"required": ["special_value"]}
    cleaned = clean_schema(
        {
            "allOf": [
                {"type": "object", "if": condition},
                {"type": "object", "then": effect},
            ]
        }
    )

    assert any(member.get("if") == condition for member in cleaned["allOf"])
    assert any(member.get("then") == effect for member in cleaned["allOf"])


def test_schema_selected_object_preserves_mixed_all_of_sibling():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "allOf": [
                {"type": "object", "properties": {"left": {"type": "string"}}},
                {"type": "string"},
            ],
            "anyOf": [{"type": "object", "properties": {"right": {"type": "string"}}}],
        }
    )

    assert cleaned["allOf"] == [
        {"type": "object", "properties": {"left": {"type": "string"}}},
        {"type": "string"},
    ]
    assert cleaned["properties"] == {"right": {"type": "string"}}


def test_schema_mixed_outer_type_stays_conjunctive_with_all_of_object():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    member = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
    }
    cleaned = clean_schema(
        {
            "type": ["object", "string"],
            "allOf": [member],
        }
    )

    assert cleaned["type"] == ["object", "string"]
    assert cleaned["allOf"] == [member]


def test_schema_nested_typeless_all_of_member_does_not_force_object_type():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    member = {"properties": {"value": {"type": "string"}}}
    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {
                "values": {
                    "type": "array",
                    "items": {"allOf": [member]},
                }
            },
        }
    )

    items = cleaned["properties"]["values"]["items"]
    assert "type" not in items
    assert items["allOf"] == [member]


def test_schema_preserves_primitive_any_of_and_untyped_array_items():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {
                "nullable": {
                    "type": "array",
                    "items": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "choice": {
                    "type": "array",
                    "items": {"enum": ["a", "b"]},
                },
            },
        }
    )

    nullable_items = cleaned["properties"]["nullable"]["items"]
    assert nullable_items["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]
    choice_items = cleaned["properties"]["choice"]["items"]
    assert choice_items == {"enum": ["a", "b"]}


def test_schema_preserves_multiple_non_null_property_types():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {
                "choice": {
                    "type": ["string", "integer", "null"],
                    "enum": [1],
                }
            },
        }
    )

    assert cleaned["properties"]["choice"] == {
        "anyOf": [{"type": "string"}, {"type": "integer"}],
        "enum": [1],
    }


@pytest.mark.parametrize(
    "constraint",
    [{"enum": [None]}, {"const": None}],
)
def test_schema_preserves_constrained_null_alternative(constraint):
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {
                "choice": {
                    "type": ["string", "null"],
                    **constraint,
                }
            },
        }
    )

    assert cleaned["properties"]["choice"]["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]


def test_schema_does_not_infer_object_from_conflicting_explicit_type():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {
                "values": {
                    "type": "array",
                    "items": {
                        "allOf": [
                            {
                                "type": "string",
                                "properties": {"ignored": {"type": "string"}},
                            }
                        ]
                    },
                }
            },
        }
    )

    assert cleaned["properties"]["values"]["items"]["allOf"][0]["type"] == "string"


@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
def test_schema_object_union_preserves_sibling_constraints(union):
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "required": ["tenant"],
            "additionalProperties": False,
            union: [
                {
                    "type": "object",
                    "properties": {"tenant": {"type": "string"}},
                },
                {"type": "string"},
            ],
        }
    )

    assert cleaned["type"] == "object"
    sibling, selected = cleaned["allOf"]
    assert sibling["type"] == "object"
    assert sibling["required"] == ["tenant"]
    assert sibling["additionalProperties"] is False
    assert not sibling.get("properties")
    assert selected == {
        "type": "object",
        "properties": {"tenant": {"type": "string"}},
    }


@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
def test_schema_object_union_keeps_outer_unevaluated_properties_with_fields(union):
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "unevaluatedProperties": False,
            union: [
                {
                    "type": "object",
                    "properties": {"tenant": {"type": "string"}},
                    "required": ["tenant"],
                },
                {"type": "null"},
            ],
        }
    )

    assert cleaned == {
        "type": "object",
        "properties": {"tenant": {"type": "string"}},
        "required": ["tenant"],
        "unevaluatedProperties": False,
    }


@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
def test_schema_object_union_keeps_mixed_sibling_type_conjunctive(union):
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    selected = {
        "type": "object",
        "properties": {"tenant": {"type": "string"}},
    }
    cleaned = clean_schema(
        {
            "type": ["object", "string"],
            union: [selected],
        }
    )

    assert cleaned["type"] == "object"
    assert cleaned["allOf"] == [
        {"type": ["object", "string"]},
        selected,
    ]


def test_schema_preserves_exclusivity_across_multiple_one_of_objects():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    alternatives = [
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
        },
        {
            "type": "object",
            "properties": {"b": {"type": "string"}},
            "required": ["b"],
        },
    ]
    cleaned = clean_schema({"oneOf": alternatives})

    assert cleaned["oneOf"] == alternatives


def test_schema_preserves_every_object_alternative_in_any_of():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    alternatives = [
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
        },
        {
            "type": "object",
            "properties": {"b": {"type": "string"}},
            "required": ["b"],
        },
    ]
    cleaned = clean_schema({"anyOf": alternatives})

    assert cleaned["anyOf"] == alternatives


def test_schema_retains_nullable_type_when_other_constraints_may_select_null():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {
                "value": {
                    "type": ["string", "null"],
                    "not": {"type": "string"},
                }
            },
        }
    )

    assert cleaned["properties"]["value"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "not": {"type": "string"},
    }


def test_schema_preserves_null_only_property_type():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    cleaned = clean_schema(
        {
            "type": "object",
            "properties": {"unset": {"type": ["null"]}},
            "required": ["unset"],
        }
    )

    assert cleaned["properties"]["unset"]["type"] == "null"


def test_schema_rejects_nonstring_required_members():
    from ge_core.benchmark_agents.enterpriseops_tools import clean_schema

    with pytest.raises(ValueError, match="required schema list"):
        clean_schema(
            {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id", 1],
            }
        )
