"""Provider-neutral structured input, schema, and output for task taxonomy."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from decimal import Decimal

from ge_core.task_taxonomy import (
    TAXONOMY_REGISTRY,
    AxisDecision,
    PrimaryChoice,
    SecondaryScore,
    TaxonomyAxis,
    TaxonomyEvidence,
    TaxonomyRegistry,
)
from ge_core.taxonomy_evidence import taxonomy_classifier_record

_MAX_OUTPUT_BYTES = 1_048_576


def structured_taxonomy_evidence(
    evidence: TaxonomyEvidence,
    *,
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
) -> dict[str, object]:
    """Build the bounded evidence and registry definitions visible to a model."""
    return {
        "evidence": taxonomy_classifier_record(evidence),
        "definitions": {
            axis.value: {term.key: term.definition for term in registry.terms_for(axis)}
            for axis in registry.axes
        },
    }


def structured_taxonomy_instruction(
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
) -> str:
    """Return the instruction both fallback routes send with the evidence."""
    primary_axes = ", ".join(
        axis.value
        for axis in registry.axes
        if registry.policy_for(axis).requires_primary
    )
    definitions = " ".join(
        policy.definition for policy in registry.policies if policy.definition
    )
    return (
        "Classify the benchmark task using only the supplied closed "
        "taxonomy. Return every label's probability, plus one primary "
        f"for each required axis: {primary_axes}. {definitions}"
    )


def structured_taxonomy_schema(
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
) -> dict[str, object]:
    """Return the strict JSON schema derived from the closed registry."""
    properties: dict[str, object] = {}
    for axis in registry.axes:
        terms = registry.terms_for(axis)
        axis_properties: dict[str, object] = {
            "scores": {
                "type": "object",
                "properties": {
                    term.key: {"type": "number", "minimum": 0, "maximum": 1}
                    for term in terms
                },
                "required": [term.key for term in terms],
                "additionalProperties": False,
            }
        }
        required = ["scores"]
        if registry.policy_for(axis).requires_primary:
            axis_properties.update(
                primary_key={
                    "type": "string",
                    "enum": [term.key for term in terms],
                },
                primary_confidence={
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                },
            )
            required.extend(("primary_key", "primary_confidence"))
        properties[axis.value] = {
            "type": "object",
            "properties": axis_properties,
            "required": required,
            "additionalProperties": False,
        }
    return {
        "type": "object",
        "properties": properties,
        "required": [axis.value for axis in registry.axes],
        "additionalProperties": False,
    }


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("structured taxonomy output must be an object")
    return value


def _exact_keys(value: Mapping[str, object], expected: set[str]) -> None:
    if set(value) != expected:
        raise ValueError("structured taxonomy output has unexpected fields")


def _probability(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("structured taxonomy probability must be numeric")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("structured taxonomy probability is out of range") from exc
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise ValueError("structured taxonomy probability is out of range")
    return result


def _axis_decision(
    output: Mapping[str, object], axis: TaxonomyAxis, registry: TaxonomyRegistry
) -> AxisDecision:
    value = _mapping(output.get(axis.value))
    policy = registry.policy_for(axis)
    required = {"scores"}
    if policy.requires_primary:
        required.update(("primary_key", "primary_confidence"))
    _exact_keys(value, required)

    terms = registry.terms_for(axis)
    expected = {term.key for term in terms}
    scores = _mapping(value["scores"])
    _exact_keys(scores, expected)
    parsed_scores = {key: _probability(score) for key, score in scores.items()}

    primary: PrimaryChoice | None = None
    if policy.requires_primary:
        primary_key = value["primary_key"]
        if not isinstance(primary_key, str) or primary_key not in expected:
            raise ValueError("structured taxonomy primary label is unregistered")
        primary = PrimaryChoice(primary_key, _probability(value["primary_confidence"]))
    secondary = tuple(
        SecondaryScore(term.key, parsed_scores[term.key])
        for term in terms
        if primary is None or term.key != primary.key
    )
    return AxisDecision(axis, primary=primary, secondary=secondary)


def normalize_structured_taxonomy_output(
    content: str,
    *,
    registry: TaxonomyRegistry = TAXONOMY_REGISTRY,
) -> tuple[AxisDecision, ...]:
    """Parse bounded JSON and normalize exact, registered taxonomy output."""
    if not isinstance(content, str):
        raise ValueError("structured taxonomy output must be JSON text")
    try:
        if len(content.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise ValueError("structured taxonomy output exceeds the size limit")
        output = _mapping(json.loads(content, parse_float=Decimal))
        _exact_keys(output, {axis.value for axis in registry.axes})
        return tuple(_axis_decision(output, axis, registry) for axis in registry.axes)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("invalid structured taxonomy output") from exc


__all__ = [
    "normalize_structured_taxonomy_output",
    "structured_taxonomy_evidence",
    "structured_taxonomy_instruction",
    "structured_taxonomy_schema",
]
