"""The reward map: which recorded dimension is a task's score and which marks it solved.

A task's `reward` is a mean from 0 to 1; "solved" (the pass@k measure) is a separate
fact. A dataset whose grader keeps another number in `reward` declares it on a row here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ge_core.models.trial import PREFERRED_REWARD_DIMENSION

#: A trial is solved when its pass dimension reaches this value.
SOLVED_AT = 1.0


@dataclass(frozen=True, slots=True)
class RewardMapRow:
    """One dataset's contract: the score dimension, the pass dimension, and an optional
    sentinel score, read as 0 after agent output and as not scored without it."""

    score: str = PREFERRED_REWARD_DIMENSION
    passed: str = PREFERRED_REWARD_DIMENSION
    sentinel: float | None = None


@dataclass(frozen=True, slots=True)
class ProjectedReward:
    """What one trial's recorded dimensions say: its score, whether it is solved,
    whether its grader wrote the row's sentinel, and whether that left it unscored."""

    score: float | None
    solved: bool | None
    unscored: bool = False
    sentinel: bool = False


#: Today's behavior: `reward` is the score and `reward >= 1` is solved.
DEFAULT_ROW = RewardMapRow()

#: Rows by catalog dataset id, for graders GE adopts as written.
REWARD_MAP_BY_DATASET: Mapping[str, RewardMapRow] = {
    # tests/grader.py:312,328 -- reward is "resolved"; f2p is f2p_passed / f2p_total.
    "datacurve/deep-swe-1-1": RewardMapRow(score="f2p"),
    # test.sh writes reward, solve, precision, recall and f1.
    "hil-bench/hil-bench": RewardMapRow(score="f1"),
    # test.sh: reward is 1.0 only when strict; criterion_fraction is the partial credit.
    "blobfishai/domainbench-24": RewardMapRow(score="criterion_fraction"),
    # reward.toml `threshold 1.0` over 12 and 6 binary criteria; mean_score is the mean.
    "apex-agents/apex-agents": RewardMapRow(score="mean_score"),
    "apex-accounting/apex-accounting": RewardMapRow(score="mean_score"),
    # reward.toml `threshold 1.0` over 19 binary criteria; mean_score is the mean.
    "surgeai/complex-constraints": RewardMapRow(score="mean_score"),
    # reward.py: reward is the strict `passed`; composite is the graded score.
    "aniriswu/officeeditbench": RewardMapRow(score="composite"),
    # check.py: reward is upstream's task_completed_correctly; partial_credit beside.
    "automationbench/automationbench": RewardMapRow(score="partial_credit"),
    # Both graders write -1 for the agent's failure: sldbench when no law.py was
    # submitted, SCALER's grade.py for a wrong or missing answer (1 if right, else -1).
    "sldbench/sldbench": RewardMapRow(sentinel=-1.0),
    "repo2rlenv-scaler/repo2rlenv-scaler": RewardMapRow(sentinel=-1.0),
    # Plugin templates on a shared family: reward is the mean, all_pass the verdict.
    "dolphinbench/dolphinbench": RewardMapRow(passed="all_pass"),
    "scaleai/scipredict-bk": RewardMapRow(passed="all_pass"),
    "scaleai/scipredict-nbk": RewardMapRow(passed="all_pass"),
}

#: Rows by dataset pipeline family, for plugin templates whose one grader every dataset
#: of the family shares; a trial lacking a named dimension falls back to `reward`, so a
#: bundle published before its template wrote the verdict key still solves on `reward`.
REWARD_MAP_BY_FAMILY: Mapping[str, RewardMapRow] = {
    # collector/grade.py:271 -- reward 1.0 or 0.0, pass_fraction beside.
    "compose-swe": RewardMapRow(score="pass_fraction", passed="resolved"),
    # tests/.lib/grade.py:141 -- reward 1.0 only when every f2p and p2p test passes.
    "compose-swe-observability": RewardMapRow(
        score="f2p_pass_fraction", passed="resolved"
    ),
    # tests/test.sh:26-27 -- reward 1.0 if passed, contract_score beside.
    "deterministic-contract": RewardMapRow(score="contract_score", passed="all_pass"),
    # evaluate.py:201 -- reward 1.0 only for an exact set, f1 beside.
    "deepsearchqa": RewardMapRow(score="f1"),
    # compare.py:104-115 -- reward 1.0 only if every decision matches.
    "sop-tools": RewardMapRow(score="field_accuracy", passed="all_pass"),
    # grade.py:131 -- reward 1.0 only with no mismatched cell.
    "spreadsheet-cellmatch": RewardMapRow(score="cell_accuracy", passed="all_pass"),
    # grade.py: reward was "resolved"; the template now writes the f2p mean beside it.
    "swe-class": RewardMapRow(passed="resolved"),
    # test.sh: reward was the strict rubric verdict, ars (average rubric score) beside.
    "visualtoolbench": RewardMapRow(score="ars", passed="all_pass"),
    # grade.py: reward is the verifier pass rate, all_pass the strict verdict.
    "compose-gym": RewardMapRow(passed="all_pass"),
    # test.sh: accuracy is 1 only at 100% modification and 99.8% regression;
    # judge_chart.py (viz): reward is the checklist accuracy, all_pass upstream's 0.7.
    "spreadsheet-golden": RewardMapRow(
        score="modification_accuracy", passed="all_pass"
    ),
}


def sentinel_scores() -> frozenset[float]:
    """Every sentinel score a row declares, dataset and family rows alike."""
    rows = (*REWARD_MAP_BY_DATASET.values(), *REWARD_MAP_BY_FAMILY.values())
    return frozenset(row.sentinel for row in rows if row.sentinel is not None)


def matching_reward_key(
    datasets: Iterable[str], families: Iterable[str] = ()
) -> str | None:
    """The registry key a task in *datasets* of pipeline *families* matches: a dataset
    id first, then `family:<name>`; None when it takes today's default."""
    # Review (#1265): sorting only makes the walk stable; no task, with its fork
    # ancestors, is in two mapped datasets or families whose rows differ (157,045
    # tasks, 2026-10-28), so no row is chosen by name order.
    for dataset in sorted(datasets):
        if dataset in REWARD_MAP_BY_DATASET:
            return dataset
    for family in sorted(families):
        if family in REWARD_MAP_BY_FAMILY:
            return f"family:{family}"
    return None


def reward_row_for_key(key: str | None) -> RewardMapRow:
    """The row *key* names, or today's default for None."""
    if key is None:
        return DEFAULT_ROW
    if key.startswith("family:"):
        return REWARD_MAP_BY_FAMILY[key.removeprefix("family:")]
    return REWARD_MAP_BY_DATASET[key]


def resolve_reward_row(
    datasets: Iterable[str], families: Iterable[str] = ()
) -> RewardMapRow:
    """The row for a task in *datasets* of pipeline *families*, else the default."""
    return reward_row_for_key(matching_reward_key(datasets, families))


def project_reward(
    scored: Mapping[str, float], row: RewardMapRow, *, worked: bool
) -> ProjectedReward:
    """Read one trial's scored dimensions through *row*; a dimension the trial lacks
    falls back to `reward`; the sentinel is 0 if the agent *worked*, else not scored."""
    fallback = scored.get(PREFERRED_REWARD_DIMENSION)
    score = scored.get(row.score, fallback)
    if row.sentinel is not None and score == row.sentinel:
        if worked:
            return ProjectedReward(score=0.0, solved=False, sentinel=True)
        return ProjectedReward(score=None, solved=None, unscored=True, sentinel=True)
    passed = scored.get(row.passed, fallback)
    return ProjectedReward(
        score=score, solved=None if passed is None else passed >= SOLVED_AT
    )
