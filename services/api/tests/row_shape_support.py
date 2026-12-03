"""Transient rows shaped as production writes them, and checks on their shape."""

import re
from typing import Any
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.base import PG_DIGEST_REGEX
from ge_api.db.tables import TrialCriterionResult, TrialReward
from ge_api.services.results import criterion_row_values
from ge_core.harbor.reward_details import CriterionResult
from ge_core.models.trial import RewardStatus

DIGEST = "sha256:" + "a" * 64


def is_stored_digest(value: str | None) -> bool:
    """Whether *value* is a digest in the shape the tables' format checks accept."""
    return value is not None and re.search(PG_DIGEST_REGEX, value) is not None


def unset_required(row: Any) -> list[str]:
    """Names of the non-null columns with no default that *row* leaves unset."""
    return [
        attr.key
        for attr in sa.inspect(type(row)).column_attrs
        for column in attr.columns
        if not column.nullable
        and column.default is None
        and column.server_default is None
        and getattr(row, attr.key) is None
    ]


def scored_reward(trial_id: UUID, dimension: str, value: float) -> TrialReward:
    """A scored reward row as the table stores it, with its status set."""
    return TrialReward(
        trial_id=trial_id,
        dimension=dimension,
        value=value,
        status=RewardStatus.SCORED,
        error=None,
        attempts=None,
        kind=None,
    )


def scored_criterion(trial_id: UUID, criterion_id: str) -> TrialCriterionResult:
    """A scored `reward` criterion row, built by ingest's own row builder."""
    result = CriterionResult(
        dimension="reward",
        criterion_id=criterion_id,
        criterion_name=None,
        score=1.0,
        weight=None,
        passed=True,
        raw=None,
        reasoning=None,
        description=None,
        status=RewardStatus.SCORED,
        error=None,
        attempts=None,
        kind=None,
        judge_agent=None,
        judge_model=None,
    )
    return TrialCriterionResult(**criterion_row_values(trial_id, result))
