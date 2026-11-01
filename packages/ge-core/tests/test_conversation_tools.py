"""The operation registry: what a manifest picks and what the agent is told."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ge_core.conversation_tools import (
    OPERATIONS,
    Operation,
    argument_problem,
    tool_spec,
)
from ge_core.run_plugins import ConversationSpec, plugin

REPO_PLUGINS = Path(__file__).resolve().parents[3] / "packages" / "plugins"
TASK_QA_TOOLS = tool_spec(plugin("task-qa", REPO_PLUGINS).manifest.conversation)

#: The Task QA spec as shipped: an operation may join it, but none may leave it while
#: threads can resume, since Codex registers its tools only when a thread starts.
TASK_QA_SPEC = "71a7e4f9e59dfff0c6991b88bf42034704716a86388d94d74a8c911ce26968e2"


def test_task_qa_tool_spec_is_byte_identical() -> None:
    """A Task QA thread keeps the exact tool description it was started with."""
    encoded = json.dumps(TASK_QA_TOOLS, ensure_ascii=False).encode()

    assert hashlib.sha256(encoded).hexdigest() == TASK_QA_SPEC


def test_a_plugin_sees_only_the_operations_it_lists() -> None:
    """The enum and description both come from the manifest's table."""
    spec = tool_spec(
        ConversationSpec(operations=("context",), tool_description="Read context.")
    )

    assert spec[0]["description"] == "Read context."
    assert spec[0]["inputSchema"]["properties"]["operation"]["enum"] == ["context"]


def test_a_plugin_with_no_operations_has_no_tool() -> None:
    """An empty enum is not a valid schema, so the agent gets no `ge` tool at all."""
    assert tool_spec(ConversationSpec()) == []


@pytest.mark.parametrize(
    "fields,reason",
    [
        ({"operations": ("no_such_thing",), "tool_description": "d"}, "no_such_thing"),
        ({"operations": ("context",)}, "tool_description"),
    ],
)
def test_a_manifest_table_is_checked_at_load(fields, reason) -> None:
    """An unknown or undescribed operation cannot reach an agent."""
    with pytest.raises(ValueError, match=reason):
        ConversationSpec(**fields)


def test_a_typed_operation_names_the_argument_it_refuses() -> None:
    """The refusal reads as an instruction the model can follow on its next call."""
    typed = Operation(
        "pick",
        "catalog",
        arguments={
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
        },
    )

    assert argument_problem(typed, {"count": 3}) is None
    assert argument_problem(typed, {}) == (
        "pick: arguments: 'count' is a required property"
    )
    assert argument_problem(typed, {"count": "x"}) == (
        "pick: count: 'x' is not of type 'integer'"
    )


def test_an_untyped_operation_leaves_checking_to_its_handler() -> None:
    """Task QA's operations parse their own arguments and refuse in their own words."""
    assert argument_problem(Operation("context", "evidence"), {"anything": 1}) is None


@pytest.mark.parametrize(
    ("name", "arguments", "where"),
    [
        ("read_task", {"task_id": "nope"}, "task_id"),
        ("build_benchmark", {"list_id": "nope"}, "list_id"),
        ("trial_outline", {"trial_id": "nope", "path": "agent/t.json"}, "trial_id"),
    ],
)
def test_a_malformed_id_is_refused_by_name(name, arguments, where):
    """The model has to know which argument to fix."""
    assert f"{name}: {where}:" in str(argument_problem(OPERATIONS[name], arguments))
