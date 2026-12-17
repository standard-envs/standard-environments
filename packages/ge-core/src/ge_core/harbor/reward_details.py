"""Parse RewardKit's normalized per-criterion evidence.

Pinned ``harbor-rewardkit==0.1.7`` writes a mapping from reward dimension to
either one detail object or a list of component detail objects.  Criterion ids
are durable identities: this module never normalizes or redacts them because
``gt_grades`` joins on the exact upstream value.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ge_cli_core.scrubber import scrub as shape_scrub
from ge_core.models.trial import RewardStatus

MAX_TEXT_BYTES = 8_192


class InvalidRewardDetails(ValueError):
    """Reward details cannot be persisted without changing their meaning."""


@dataclass(frozen=True, slots=True)
class CriterionResult:
    dimension: str
    criterion_id: str
    criterion_name: str | None
    score: float | None
    weight: float | None
    passed: bool | None
    raw: str | None
    reasoning: str | None
    description: str | None
    status: RewardStatus
    error: str | None
    attempts: int | None
    kind: str | None
    judge_agent: str | None
    judge_model: str | None


def _number(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRewardDetails(f"criterion {field} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise InvalidRewardDetails(f"criterion {field} must be finite")
    return number


def _storable(text: str) -> bool:
    """Whether a text column can hold *text* as written: no NUL, valid UTF-8."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in text


def bounded_reward_text(
    value: object, scrub: Callable[[str], str] = shape_scrub
) -> str | None:
    """*value* as scrubbed text of at most `MAX_TEXT_BYTES`; text no column can hold
    is refused, never rewritten, which could change its meaning or undo the scrub."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if not _storable(text):
        raise InvalidRewardDetails("reward details hold text no store can keep")
    safe = scrub(text)
    encoded = safe.encode("utf-8")
    if len(encoded) <= MAX_TEXT_BYTES:
        return safe
    return encoded[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore")


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def detail_leaves(value: object) -> list[Mapping[str, Any]]:
    """The leaf details of one dimension: a 0.1 object or list, or a RewardKit 0.2
    group whose `components[].detail` nest further groups or leaves."""
    if isinstance(value, list):
        if not all(isinstance(item, Mapping) for item in value):
            raise InvalidRewardDetails("reward component details must be objects")
        return [leaf for item in value for leaf in detail_leaves(item)]
    if not isinstance(value, Mapping):
        return []
    components = value.get("components")
    if value.get("kind") != "group" or components is None:
        return [value]
    if not isinstance(components, list) or not all(
        isinstance(component, Mapping) for component in components
    ):
        raise InvalidRewardDetails("reward group components must be objects")
    return [
        leaf
        for component in components
        for leaf in detail_leaves(component.get("detail"))
    ]


def parse_reward_details(
    document: object,
    *,
    scrub: Callable[[str], str] = shape_scrub,
    keep_repeated_names: bool = False,
) -> list[CriterionResult]:
    """Return one normalized row per criterion in a RewardKit document."""
    if not isinstance(document, Mapping):
        raise InvalidRewardDetails("reward-details must be an object")

    rows: list[CriterionResult] = []
    identities: set[tuple[str, str]] = set()
    for raw_dimension, raw_detail in document.items():
        if not isinstance(raw_dimension, str) or not raw_dimension:
            raise InvalidRewardDetails("reward dimension must be a non-empty string")
        if not _storable(raw_dimension):
            raise InvalidRewardDetails("reward dimension is not storable text")
        dimension = scrub(raw_dimension)
        if dimension != raw_dimension:
            raise InvalidRewardDetails(
                "reward dimension contains credential material; "
                "refusing identity rewrite"
            )

        leaves = detail_leaves(raw_detail)
        labelled = (
            [
                check
                for leaf in leaves
                if isinstance(leaf.get("criteria"), list)
                for check in leaf["criteria"]
                if isinstance(check, Mapping)
            ]
            if keep_repeated_names
            else []
        )
        declared = {c["id"] for c in labelled if isinstance(c.get("id"), str)}
        reserved = declared | {
            c["name"] for c in labelled if isinstance(c.get("name"), str)
        }
        occurrences: dict[str, int] = {}
        for detail in leaves:
            criteria = detail.get("criteria")
            if criteria is None:
                continue
            if not isinstance(criteria, list):
                raise InvalidRewardDetails("reward criteria must be an array")
            kind = bounded_reward_text(_optional_string(detail.get("kind")), scrub)
            judge = detail.get("judge")
            if not isinstance(judge, Mapping):
                judge = {}
            judge_agent = bounded_reward_text(
                _optional_string(judge.get("agent")), scrub
            )
            judge_model = bounded_reward_text(
                _optional_string(judge.get("model")), scrub
            )
            detail_attempts = detail.get("attempts")
            if detail_attempts is not None and (
                isinstance(detail_attempts, bool)
                or not isinstance(detail_attempts, int)
                or detail_attempts < 0
            ):
                raise InvalidRewardDetails(
                    "reward detail attempts must be a non-negative integer"
                )

            explicit_ids = {
                criterion.get("id")
                for criterion in criteria
                if isinstance(criterion, Mapping)
                and isinstance(criterion.get("id"), str)
            }
            for criterion in criteria:
                if not isinstance(criterion, Mapping):
                    raise InvalidRewardDetails("reward criterion must be an object")
                # RewardKit writes `id` only when a criterion sets one, and always its
                # `name`; a name that is another criterion's explicit id yields to it.
                criterion_id = criterion.get("id")
                if criterion_id is None:
                    criterion_id = criterion.get("name")
                    if (
                        not keep_repeated_names
                        and isinstance(criterion_id, str)
                        and criterion_id in explicit_ids
                    ):
                        continue
                if criterion_id is None:
                    continue
                if not isinstance(criterion_id, str) or not criterion_id:
                    raise InvalidRewardDetails(
                        "criterion id must be a non-empty string"
                    )
                if not _storable(criterion_id):
                    raise InvalidRewardDetails("criterion id is not storable text")
                if scrub(criterion_id) != criterion_id:
                    raise InvalidRewardDetails(
                        "criterion id contains credential material; "
                        "refusing identity rewrite"
                    )
                if criterion.get("id") is None and keep_repeated_names:
                    name = criterion_id
                    index = occurrences.get(name, 0) + 1
                    if index > 1 or name in declared:
                        index = max(index, 2)
                        while f"{name}#{index}" in reserved:
                            index += 1
                        criterion_id = f"{name}#{index}"
                        if scrub(criterion_id) != criterion_id:
                            raise InvalidRewardDetails("unsafe criterion occurrence id")
                    occurrences[name] = index
                identity = (dimension, criterion_id)
                if identity in identities:
                    if criterion.get("id") is None and not keep_repeated_names:
                        continue
                    raise InvalidRewardDetails(
                        "duplicate criterion id within one reward dimension"
                    )
                identities.add(identity)

                error = bounded_reward_text(criterion.get("error"), scrub)
                if error is not None and not error.strip():
                    error = None
                weight_value = criterion.get("weight")
                weight = (
                    _number(weight_value, field="weight")
                    if weight_value is not None
                    else None
                )
                if weight is not None and weight < 0:
                    raise InvalidRewardDetails("criterion weight must be non-negative")

                if error:
                    status = RewardStatus.ERRORED
                    score = None
                    passed = None
                    attempts = detail_attempts if detail_attempts is not None else 1
                else:
                    status = RewardStatus.SCORED
                    score = _number(criterion.get("value"), field="value")
                    passed = score > 0.0
                    attempts = detail_attempts

                rows.append(
                    CriterionResult(
                        dimension=dimension,
                        criterion_id=criterion_id,
                        criterion_name=bounded_reward_text(
                            criterion.get("name"), scrub
                        ),
                        score=score,
                        weight=weight,
                        passed=passed,
                        raw=bounded_reward_text(criterion.get("raw"), scrub),
                        reasoning=bounded_reward_text(
                            criterion.get("reasoning"), scrub
                        ),
                        description=bounded_reward_text(
                            criterion.get("description"), scrub
                        ),
                        status=status,
                        error=error,
                        attempts=attempts,
                        kind=kind,
                        judge_agent=judge_agent,
                        judge_model=judge_model,
                    )
                )
    return rows


__all__ = [
    "CriterionResult",
    "InvalidRewardDetails",
    "detail_leaves",
    "parse_reward_details",
    "bounded_reward_text",
    "merge_reward_detail_document",
]


def merge_reward_detail_document(
    collected: dict[str, Any], document: Mapping[str, Any], prefix: str | None = None
) -> None:
    """Share root/step dimension names and reject collisions before classification."""
    for dimension, detail in document.items():
        if not isinstance(dimension, str):
            raise InvalidRewardDetails("reward dimension must be a string")
        name = f"{prefix}/{dimension}" if prefix else dimension
        if name in collected:
            raise InvalidRewardDetails("duplicate reward dimension")
        collected[name] = detail
