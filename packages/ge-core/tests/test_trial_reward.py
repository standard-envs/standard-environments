from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_core.models.trial import RewardStatus, TrialReward


def test_scored_reward_requires_value_and_forbids_error() -> None:
    reward = TrialReward(
        trial_id=uuid4(), dimension="accuracy", value=0.75, status="scored"
    )
    assert reward.status is RewardStatus.SCORED

    with pytest.raises(ValidationError, match="requires value"):
        TrialReward(trial_id=uuid4(), dimension="accuracy", status="scored")
    with pytest.raises(ValidationError, match="forbids error"):
        TrialReward(
            trial_id=uuid4(),
            dimension="accuracy",
            value=0.0,
            status="scored",
            error="not actually scored",
        )


def test_errored_reward_requires_error_and_forbids_value() -> None:
    reward = TrialReward(
        trial_id=uuid4(),
        dimension="judged",
        status="errored",
        error="provider unavailable",
        attempts=3,
        kind="llm",
    )
    assert reward.status is RewardStatus.ERRORED

    with pytest.raises(ValidationError, match="requires error"):
        TrialReward(trial_id=uuid4(), dimension="judged", status="errored", kind="llm")
    with pytest.raises(ValidationError, match="requires error"):
        TrialReward(
            trial_id=uuid4(),
            dimension="judged",
            status="errored",
            error="   ",
            kind="llm",
        )
    with pytest.raises(ValidationError, match="forbids value"):
        TrialReward(
            trial_id=uuid4(),
            dimension="judged",
            value=0.0,
            status="errored",
            error="provider unavailable",
            kind="llm",
        )


@pytest.mark.parametrize("attempts", [-1, True])
def test_reward_attempts_reject_invalid_values(attempts) -> None:
    with pytest.raises(ValidationError, match="attempts"):
        TrialReward(
            trial_id=uuid4(),
            dimension="judged",
            status="errored",
            error="provider unavailable",
            attempts=attempts,
            kind="llm",
        )


def test_reward_kind_is_required_only_for_errored_outcomes() -> None:
    with pytest.raises(ValidationError, match="requires error/kind"):
        TrialReward(
            trial_id=uuid4(),
            dimension="judged",
            status="errored",
            error="provider unavailable",
            kind="   ",
        )
    with pytest.raises(ValidationError, match="forbids error/kind"):
        TrialReward(
            trial_id=uuid4(),
            dimension="accuracy",
            status="scored",
            value=1.0,
            kind="programmatic",
        )
