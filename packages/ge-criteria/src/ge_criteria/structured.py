"""Structured-output criteria: JSON Schema, JSONPath, and calendar files.

Rewardkit's ``json_key_equals`` and ``json_path_equals`` cover top-level keys
and dot-separated paths compared for equality. Two things they cannot express
are exactly what structured-output grading needs:

1. **Shape validity.** "Is this valid against the schema the task specified"
   is a different question from "does field X equal Y", and it is the one that
   matters when the agent is asked to emit a document rather than an answer.
2. **Real JSONPath with operators.** ``$.items[*].price`` selects many nodes;
   asking whether all of them exceed 0 is a threshold question over a set, not
   an equality on a scalar.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from rewardkit import criterion

from ._compare import compare
from ._missing import missing_artifact_fails
from ._sheets import Resolver, resolve_artifact, resolve_reference


class StructuredError(ValueError):
    """Raised when a document cannot be parsed or a rubric is malformed."""


def _load_json(workspace: Path, path: str, resolver: Resolver | None = None) -> Any:
    """Parse *path* as JSON, found by *resolver* (the agent's output by default)."""
    resolve = resolve_artifact if resolver is None else resolver
    with resolve(workspace, path) as artifact:
        suffix = artifact.suffix.lower()
        try:
            with io.TextIOWrapper(
                artifact.stream(), encoding="utf-8-sig", errors="replace"
            ) as text:
                if suffix in {".jsonl", ".ndjson"}:
                    return [json.loads(line) for line in text if line.strip()]
                return json.load(text)
        except json.JSONDecodeError as exc:
            raise StructuredError(f"{path} is not valid JSON: {exc}") from exc


@criterion(description="{path} is valid JSON", shared=True)
@missing_artifact_fails
def json_parses(workspace: Path, path: str) -> bool:
    """Check that a file is parseable JSON (or JSONL, by suffix).

    Returns False rather than raising on malformed input: an agent emitting
    broken JSON is a task failure, not a rubric bug.
    """
    try:
        _load_json(workspace, path)
    except StructuredError:
        return False
    return True


@criterion(description="{path} validates against {schema}", shared=True)
@missing_artifact_fails
def json_schema_valid(
    workspace: Path,
    path: str,
    schema: str | dict[str, Any],
    mode: str = "all",
) -> bool | float:
    """Validate a JSON document against a JSON Schema.

    Args:
        schema: Either a path to a schema file inside the workspace, or the
            schema inline as a dict. Inline keeps single-constraint rubrics
            readable; a path keeps a real contract in one place.
        mode: ``all`` for valid/invalid. ``ratio`` scores the fraction of
            top-level array items that validate, which turns "the agent got
            8 of 10 records right" into partial credit instead of zero.

    Raises:
        StructuredError: If the schema itself is invalid -- an authoring bug
            that must not be reported as a failing task.
    """
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    document = _load_json(workspace, path)
    definition = (
        schema
        if isinstance(schema, dict)
        else _load_json(workspace, schema, resolve_reference)
    )

    try:
        Draft202012Validator.check_schema(definition)
    except SchemaError as exc:
        raise StructuredError(f"invalid JSON Schema: {exc.message}") from exc

    validator = Draft202012Validator(definition)

    if mode == "all":
        return validator.is_valid(document)
    if mode == "ratio":
        if not isinstance(document, list):
            raise StructuredError(
                "mode='ratio' needs a top-level JSON array, "
                f"got {type(document).__name__}"
            )
        if not document:
            return 0.0
        return sum(validator.is_valid(item) for item in document) / len(document)

    raise StructuredError(f"unknown mode {mode!r}; expected 'all' or 'ratio'")


def _select(document: Any, expression: str) -> list[Any]:
    from jsonpath_ng.ext import parse

    try:
        return [match.value for match in parse(expression).find(document)]
    except Exception as exc:  # jsonpath_ng raises bare Exception on syntax errors
        raise StructuredError(f"invalid JSONPath {expression!r}: {exc}") from exc


@criterion(
    description=(
        "{path} {expression} {op} expected={expected} min={minimum} max={maximum}"
    ),
    shared=True,
)
@missing_artifact_fails
def json_query_matches(
    workspace: Path,
    path: str,
    expression: str,
    op: str = "exact_match",
    expected: Any = None,
    minimum: float | None = None,
    maximum: float | None = None,
    mode: str = "all",
    case_sensitive: bool = False,
) -> bool | float:
    """Check nodes selected by a JSONPath expression.

    Unlike rewardkit's ``json_path_equals``, this takes full JSONPath
    (including filters via ``jsonpath_ng.ext``) and any comparison operator,
    so a rubric can say "every line item costs more than zero" in one line.

    Args:
        expression: JSONPath, e.g. ``$.items[*].price`` or
            ``$.orders[?(@.status=='paid')].id``.
        op: Any operator from ``ge_criteria._compare``.
        mode: ``all`` (every selected node passes), ``any``, or ``ratio``
            for the fraction that pass.

    An expression selecting nothing scores 0.0 / False -- an absent field is
    not a satisfied constraint.
    """
    matches = _select(_load_json(workspace, path), expression)
    if not matches:
        return 0.0 if mode == "ratio" else False

    results = [
        compare(
            value,
            op,
            expected=expected,
            minimum=minimum,
            maximum=maximum,
            case_sensitive=case_sensitive,
        )
        for value in matches
    ]

    if mode == "all":
        return all(results)
    if mode == "any":
        return any(results)
    if mode == "ratio":
        return sum(results) / len(results)
    raise StructuredError(f"unknown mode {mode!r}; expected 'all', 'any', or 'ratio'")


@criterion(description="{path} node count at {expression} {op} {expected}", shared=True)
@missing_artifact_fails
def json_query_count(
    workspace: Path,
    path: str,
    expression: str,
    expected: int,
    op: str = "equals_number",
) -> bool:
    """Check how many nodes a JSONPath expression selects."""
    count = len(_select(_load_json(workspace, path), expression))
    return compare(
        count,
        op,
        expected=expected,
        minimum=float(expected),
        maximum=float(expected),
    )


def _is_subset(expected: Any, actual: Any) -> bool:
    """Recursive containment: every key/value in *expected* appears in *actual*.

    Lists are compared by containment per element, not by index, so an extra
    trailing element in the actual output does not fail the check. Scalars
    compare by equality.
    """
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(
            key in actual and _is_subset(value, actual[key])
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        return all(
            any(_is_subset(item, candidate) for candidate in actual)
            for item in expected
        )
    return expected == actual


@criterion(description="{path} contains the structure in {expected_path}", shared=True)
@missing_artifact_fails
def json_contains(workspace: Path, path: str, expected_path: str) -> bool:
    """Check that a JSON document contains an expected sub-structure.

    This is the "golden file, but tolerant" check: the reference lists only
    the fields that matter, and extra fields in the output are allowed. It is
    the right default for grading generated JSON, where timestamps and ids
    legitimately differ every run.
    """
    return _is_subset(
        _load_json(workspace, expected_path, resolve_reference),
        _load_json(workspace, path),
    )


@criterion(description="{path} has an event where {field} {op} {expected}", shared=True)
@missing_artifact_fails
def ical_event_matches(
    workspace: Path,
    path: str,
    field: str = "SUMMARY",
    op: str = "contains",
    expected: Any = None,
    case_sensitive: bool = False,
) -> bool:
    """Check that a calendar file holds at least one matching VEVENT.

    Args:
        field: An iCalendar property name, e.g. ``SUMMARY``, ``LOCATION``,
            ``DTSTART``, ``ORGANIZER``.
        op: Any operator from ``ge_criteria._compare``.

    Matching is existential by design -- a calendar with the right meeting
    plus unrelated ones is correct.
    """
    from icalendar import Calendar

    with resolve_artifact(workspace, path) as artifact:
        raw = artifact.read_bytes()
    calendar = Calendar.from_ical(raw)

    for component in calendar.walk("VEVENT"):
        value = component.get(field)
        if value is None:
            continue
        text = getattr(value, "dt", value)
        if compare(str(text), op, expected=expected, case_sensitive=case_sensitive):
            return True
    return False


__all__ = [
    "ical_event_matches",
    "json_contains",
    "json_parses",
    "json_query_count",
    "json_query_matches",
    "json_schema_valid",
]
