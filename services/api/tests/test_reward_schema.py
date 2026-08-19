from __future__ import annotations

import pytest
from pydantic import ValidationError

from ge_api.schemas import TrialRewardRead
from ge_core.models.trial import RewardStatus


def test_reward_wire_schema_uses_shared_status_and_outcome_invariants() -> None:
    scored = TrialRewardRead(
        dimension="accuracy",
        value=0.75,
        status="scored",
        error=None,
        attempts=None,
        kind=None,
    )
    assert scored.status is RewardStatus.SCORED

    with pytest.raises(ValidationError, match="requires value"):
        TrialRewardRead(
            dimension="accuracy",
            value=None,
            status="scored",
            error=None,
            attempts=None,
            kind=None,
        )
    with pytest.raises(ValidationError, match="forbids value"):
        TrialRewardRead(
            dimension="judged",
            value=0.0,
            status="errored",
            error="provider unavailable",
            attempts=3,
            kind="llm",
        )
