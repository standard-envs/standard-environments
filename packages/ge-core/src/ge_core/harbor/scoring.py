"""What "the main score" of a trial means. One definition, for every caller.

The validity gate asks a task two questions -- does nop score 0.0, does oracle
score 1.0 -- and both are questions about a single number extracted from a
reward *map*. The CLI asks them from a contributor's laptop against a
`reward.json` on disk; the worker asks them server-side against `trial_rewards`
rows. If those two extract the number differently, a task passes the gate
locally and fails it on the server, and there is no way to tell which answer is
the real one.

So it lives here rather than in either caller. `ge-cli` declares no dependency
on the services and `services/worker` declares none on `ge-cli`, which makes
`ge-core` the only place both can reach -- and the right one anyway, since this
is an interpretation of Harbor's data model rather than of ours.
"""

from __future__ import annotations

from collections.abc import Mapping

from ge_core.evaluation import OUTPUT_INTEGRITY, EvaluationMode


class NoMainScore(ValueError):
    """A reward map with no unambiguous headline score.

    Its own type because the gate has to tell "the task scored badly" from
    "the task is authored in a way that has no single score", and the second
    is an authoring defect the contributor must fix rather than a result.
    """


def main_score(
    rewards: Mapping[str, float],
    evaluation_mode: EvaluationMode | str = EvaluationMode.SCORED,
) -> float:
    """Extract the score Harbor treats as *the* reward.

    Rewardkit names the aggregate `reward` when a root `tests/reward.toml`
    defines one, and a bare `reward.txt` is parsed into exactly that key
    (`harbor.verifier.verifier._parse_reward_text`). Without an aggregate, a
    single-dimension task has exactly one key and it is unambiguous.

    More than one dimension and no aggregate is an authoring gap, so it raises
    rather than guessing which dimension the gate should judge the task on --
    guessing would make the gate's verdict depend on dictionary order.
    """
    if evaluation_mode == EvaluationMode.HUMAN_PREFERENCE:
        if OUTPUT_INTEGRITY not in rewards or rewards[OUTPUT_INTEGRITY] not in (0, 1):
            raise NoMainScore(
                "human_preference requires root output_integrity of 0 or 1"
            )
        return float(rewards[OUTPUT_INTEGRITY])
    if "reward" in rewards:
        return float(rewards["reward"])
    if len(rewards) == 1:
        return float(next(iter(rewards.values())))
    raise NoMainScore(
        f"cannot pick a main score from {sorted(rewards)}; add a [[reward]] "
        f'table named "reward" to tests/reward.toml'
    )
