"""Structured-output criteria: schema validity, JSONPath, and calendars."""

from __future__ import annotations

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401
from ge_criteria.structured import StructuredError


def test_json_parses(workspace):
    assert rk.json_parses("order.json")(workspace) is True


def test_malformed_json_fails_rather_than_raising(workspace):
    """An agent emitting broken JSON is a task failure, not a rubric bug."""
    assert rk.json_parses("broken.json")(workspace) is False


# --- schema validation -------------------------------------------------------


def test_schema_valid_from_file(workspace):
    assert (
        rk.json_schema_valid("order.json", schema="order.schema.json")(workspace)
        is True
    )


def test_schema_valid_inline(workspace):
    schema = {"type": "object", "required": ["order_id"]}
    assert rk.json_schema_valid("order.json", schema=schema)(workspace) is True


def test_schema_invalid_document(workspace):
    schema = {"type": "object", "required": ["not_a_field"]}
    assert rk.json_schema_valid("order.json", schema=schema)(workspace) is False


def test_schema_enum_violation(workspace):
    schema = {"type": "object", "properties": {"status": {"enum": ["void"]}}}
    assert rk.json_schema_valid("order.json", schema=schema)(workspace) is False


def test_schema_ratio_mode_gives_partial_credit(workspace):
    """Two of four records satisfy the item schema."""
    score = rk.json_schema_valid(
        "records.json", schema="record.schema.json", mode="ratio"
    )(workspace)
    assert score == pytest.approx(0.5)


def test_invalid_schema_raises(workspace):
    with pytest.raises(StructuredError, match="invalid JSON Schema"):
        rk.json_schema_valid("order.json", schema={"type": "not-a-type"})(workspace)


def test_ratio_mode_needs_an_array(workspace):
    with pytest.raises(StructuredError, match="top-level JSON array"):
        rk.json_schema_valid("order.json", schema={"type": "object"}, mode="ratio")(
            workspace
        )


# --- JSONPath ----------------------------------------------------------------


@pytest.mark.parametrize(
    "expression,op,kwargs,result",
    [
        ("$.status", "exact_match", {"expected": "paid"}, True),
        ("$.customer.tier", "exact_match", {"expected": "gold"}, True),
        ("$.items[*].price", "greater_than", {"minimum": 0}, True),
        ("$.items[*].price", "greater_than", {"minimum": 10}, False),  # 7.50 fails
        ("$.items[*].sku", "regex", {"expected": r"^W-\d$"}, True),
        ("$.items[?(@.qty>1)].sku", "exact_match", {"expected": "W-1"}, False),
    ],
)
def test_jsonpath_operators(workspace, expression, op, kwargs, result):
    assert (
        rk.json_query_matches("order.json", expression, op=op, **kwargs)(workspace)
        is result
    )


def test_jsonpath_ratio_mode(workspace):
    """Two of three prices exceed 10."""
    score = rk.json_query_matches(
        "order.json", "$.items[*].price", op="greater_than", minimum=10, mode="ratio"
    )(workspace)
    assert score == pytest.approx(2 / 3)


def test_jsonpath_any_mode(workspace):
    assert (
        rk.json_query_matches(
            "order.json", "$.items[*].price", op="less_than", maximum=10, mode="any"
        )(workspace)
        is True
    )


def test_filter_expressions_work(workspace):
    """jsonpath_ng.ext gives filters, which plain json_path_equals cannot do."""
    assert (
        rk.json_query_count("order.json", "$.items[?(@.qty>1)]", expected=2)(workspace)
        is True
    )


def test_empty_selection_is_a_failure_not_a_pass(workspace):
    """An absent field is not a satisfied constraint."""
    assert (
        rk.json_query_matches("order.json", "$.missing", op="not_empty")(workspace)
        is False
    )
    assert (
        rk.json_query_matches("order.json", "$.missing", op="not_empty", mode="ratio")(
            workspace
        )
        == 0.0
    )


def test_node_count(workspace):
    assert (
        rk.json_query_count("order.json", "$.items[*]", expected=3)(workspace) is True
    )
    assert (
        rk.json_query_count("order.json", "$.items[*]", expected=1, op="greater_than")(
            workspace
        )
        is True
    )


def test_invalid_jsonpath_raises(workspace):
    with pytest.raises(StructuredError, match="invalid JSONPath"):
        rk.json_query_matches("order.json", "$.[[[", op="not_empty")(workspace)


# --- tolerant golden file ----------------------------------------------------


def test_json_contains_allows_extra_fields(workspace):
    """The reference lists only what matters; ids and timestamps may differ."""
    assert rk.json_contains("order.json", "order.expected.json")(workspace) is True


def test_json_contains_detects_a_missing_field(workspace):
    assert rk.json_contains("order.expected.json", "order.json")(workspace) is False


# --- calendars ---------------------------------------------------------------


@pytest.mark.parametrize(
    "field,op,expected,result",
    [
        ("SUMMARY", "contains", "Standup", True),
        ("SUMMARY", "contains", "Quarterly", True),
        ("SUMMARY", "exact_match", "Retro", False),
        ("LOCATION", "exact_match", "Room B", True),
        ("DTSTART", "contains", "2026-04-01", True),
    ],
)
def test_ical_event_matching_is_existential(workspace, field, op, expected, result):
    assert (
        rk.ical_event_matches("schedule.ics", field=field, op=op, expected=expected)(
            workspace
        )
        is result
    )
