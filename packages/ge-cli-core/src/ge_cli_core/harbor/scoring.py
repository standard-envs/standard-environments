"""Interpret a Harbor reward map consistently for local and server-side gates."""

from __future__ import annotations

from collections.abc import Mapping

from ge_cli_core.harbor.seat_scores import team_rewards


class NoMainScore(ValueError):
    """A reward map with no unambiguous headline score.

    Its own type because the gate has to tell "the task scored badly" from
    "the task is authored in a way that has no single score", and the second
    is an authoring defect the contributor must fix rather than a result.
    """


def main_score(rewards: Mapping[str, float]) -> float:
    """Extract the score Harbor treats as *the* reward.

    Rewardkit names the aggregate `reward` when a root `tests/reward.toml`
    defines one, and a bare `reward.txt` is parsed into exactly that key
    (`harbor.verifier.verifier._parse_reward_text`). Without an aggregate, a
    single-dimension task has exactly one key and it is unambiguous.

    More than one dimension and no aggregate is an authoring gap, so it raises
    rather than guessing which dimension the gate should judge the task on --
    guessing would make the gate's verdict depend on dictionary order.
    """
    rewards = team_rewards(rewards)
    if "reward" in rewards:
        return float(rewards["reward"])
    if len(rewards) == 1:
        return float(next(iter(rewards.values())))
    raise NoMainScore(
        f"cannot pick a main score from {sorted(rewards)}; add a [[reward]] "
        f'table named "reward" to tests/reward.toml'
    )
