"""Pin for harbor-patches#109, read from the installed Harbor, so a pin move that scores
a chain that stopped early as if it passed every step fails here."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest


def _mean_of(
    configured: int, recorded: list[dict[str, float] | None]
) -> dict[str, float | int] | None:
    """The pinned Harbor's `mean` for a task of *configured* steps, given the rewards of
    each recorded step (None for a step whose verifier gave no result)."""
    from harbor.models.agent.context import AgentContext
    from harbor.models.trial.result import StepResult, TimingInfo
    from harbor.models.verifier.result import VerifierResult
    from harbor.trial.trial import Trial

    results = [
        StepResult(
            step_name=f"step-{index}",
            agent_result=AgentContext(),
            agent_execution=TimingInfo(),
            verifier_result=None
            if rewards is None
            else VerifierResult(rewards=rewards),
        )
        for index, rewards in enumerate(recorded)
    ]
    trial: Any = SimpleNamespace(
        result=SimpleNamespace(step_results=results),
        task=SimpleNamespace(config=SimpleNamespace(steps=[None] * configured)),
    )
    aggregate = Trial._aggregate_step_rewards(trial)
    return None if aggregate is None else aggregate.rewards


@pytest.mark.parametrize(
    ("configured", "recorded", "expected"),
    [
        pytest.param(
            2,
            [{"reward": 1.0}, {"reward": 0.5}],
            {"reward": 0.75},
            id="every step graded",
        ),
        pytest.param(
            8,
            [{"reward": 1.0}, {"reward": 1.0}],
            {"reward": 0.25},
            id="stopped after 2 of 8",
        ),
        pytest.param(
            4,
            [{"reward": 1.0}, {"reward": 1.0}, {"reward": 1.0}, None],
            {"reward": 0.75},
            id="a step without a verifier result",
        ),
    ],
)
def test_the_pin_divides_a_multi_step_mean_by_the_configured_steps(
    configured: int,
    recorded: list[dict[str, float] | None],
    expected: dict[str, float],
) -> None:
    """A step never run or never graded counts 0 in `mean`, so a partial chain reads
    low instead of 1.0 (harbor-patches#109)."""
    assert _mean_of(configured, recorded) == expected
