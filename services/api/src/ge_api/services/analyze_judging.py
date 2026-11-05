"""How a board's runs were judged, as one viewer may read it: each judge's grades, how
two judges agree on the runs both graded, a judge against itself on runs it graded more
than once, Fleiss' kappa over runs three or more judges graded, and which run groups
carry that data. Read from `trial_grades`, every grade, counted and additional."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from itertools import combinations
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from scipy import stats as scipy_stats
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeBoardConfig,
    AnalyzeBoardTrial,
    JobSubmission,
    Trial,
    TrialGrade,
    TrialOutcome,
)
from ge_api.schemas import JudgeSelectorsRead
from ge_api.services.analyze_cells import config_keys
from ge_api.services.jobs import judge_selectors_for_jobs
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.visibility import trial_visible_to
from ge_core.ports.identity import Principal

#: The label of a grade whose job named no judge: a deterministic grader.
NO_JUDGE = "no judge"
#: The reward at which Fleiss' kappa reads a grade as a pass, the board's default line.
PASS_LINE = 0.5


def judge_label(selectors: JudgeSelectorsRead | None) -> str:
    """A judge as its job's launch snapshot names it: backend, model and effort."""
    if selectors is None:
        return NO_JUDGE
    parts = [selectors.backend, selectors.model, selectors.effort]
    return " ".join(p for p in parts if p)


def _correlation(xs: Sequence[float], ys: Sequence[float]) -> dict[str, float | None]:
    """Pearson r and Spearman rho of paired values, none under three pairs or when one
    side holds one value, where neither is defined."""
    if len(xs) < 3 or len(set(xs)) < 2 or len(set(ys)) < 2:
        return {"r": None, "rho": None}
    return {
        "r": float(scipy_stats.pearsonr(xs, ys).statistic),
        "rho": float(scipy_stats.spearmanr(xs, ys).statistic),
    }


def fleiss_kappa(verdicts: Sequence[Sequence[bool]]) -> float | None:
    """Fleiss' kappa of pass/fail verdicts, one list per run with the same judge count;
    none where every verdict is the same, as chance agreement is then one."""
    n, raters = len(verdicts), len(verdicts[0]) if verdicts else 0
    if n == 0 or raters < 2:
        return None
    passes = [sum(v) for v in verdicts]
    p_pass = sum(passes) / (n * raters)
    expected = p_pass**2 + (1 - p_pass) ** 2
    if expected == 1:
        return None
    observed = (
        sum(
            (k * (k - 1) + (raters - k) * (raters - k - 1)) / (raters * (raters - 1))
            for k in passes
        )
        / n
    )
    return (observed - expected) / (1 - expected)


def summarize(
    grades: Sequence[tuple[UUID, str, float]], configs: Mapping[UUID, Collection[str]]
) -> dict[str, Any]:
    """The judging summary of (run, judge, reward) grades in submission order, with the
    groups each run counts in."""
    by_run: dict[UUID, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for run, judge, reward in grades:
        by_run[run][judge].append(reward)
    judges = sorted({judge for _, judge, _ in grades})
    pairs = []
    for a, b in combinations(judges, 2):
        both = [r for r in by_run.values() if a in r and b in r]
        xs = [sum(r[a]) / len(r[a]) for r in both]
        ys = [sum(r[b]) / len(r[b]) for r in both]
        if not both:
            continue
        diffs = [y - x for x, y in zip(xs, ys, strict=True)]
        pairs.append(
            {
                "a": a,
                "b": b,
                "runs": len(both),
                "mean_diff": sum(diffs) / len(diffs),
                "mae": sum(abs(d) for d in diffs) / len(diffs),
            }
            | _correlation(xs, ys)
        )
    retest = []
    for judge in judges:
        again = [r[judge] for r in by_run.values() if len(r.get(judge, ())) > 1]
        if not again:
            continue
        # Pooled within-run SD: every run's squared deviations over all their degrees of
        # freedom, so a run graded five times weighs more than one graded twice.
        squares = sum(sum((x - sum(g) / len(g)) ** 2 for x in g) for g in again)
        retest.append(
            {
                "judge": judge,
                "runs": len(again),
                "grades": sum(len(g) for g in again),
                "sd": math.sqrt(squares / sum(len(g) - 1 for g in again)),
                "same": sum(len(set(g)) == 1 for g in again) / len(again),
            }
            | _correlation([g[0] for g in again], [g[1] for g in again])
        )
    many = [r for r in by_run.values() if len(r) >= 3]
    # Fleiss' kappa needs the same number of verdicts per run, not the same judges
    # (Fleiss 1971 lets raters differ between subjects), so a run with more keeps its
    # first `width` by name. On the 2026-11-04 production copy no run had three judges.
    width = min((len(r) for r in many), default=0)
    verdicts = [
        [sum(r[j]) / len(r[j]) >= PASS_LINE for j in sorted(r)[:width]] for r in many
    ]
    studied: dict[str, int] = defaultdict(int)
    for run, judged in by_run.items():
        repeated = len(judged) > 1 or any(len(v) > 1 for v in judged.values())
        if repeated:
            for config in configs.get(run, ()):
                studied[config] += 1
    return {
        "judges": [
            {
                "judge": j,
                "grades": sum(len(r.get(j, ())) for r in by_run.values()),
                "runs": sum(j in r for r in by_run.values()),
            }
            for j in judges
        ],
        "pairs": pairs,
        "retest": retest,
        "fleiss": {
            "runs": len(many),
            "judges": width,
            "kappa": fleiss_kappa(verdicts),
            "line": PASS_LINE,
        }
        if many
        else None,
        "groups": [{"config": c, "runs": n} for c, n in sorted(studied.items())],
    }


async def board_judging(
    session: AsyncSession,
    principal: Principal,
    board_id: UUID,
    trial_ids: Sequence[UUID],
) -> dict[str, Any]:
    """The judging summary of a board's runs, over the grades *principal* may read, as
    the regrade counts are."""
    roots = sa.select(TrialOutcome.root_trial_id).where(
        TrialOutcome.trial_id == sa.any_(uuid_array(list(trial_ids)))
    )
    rows = (
        await session.execute(
            sa.select(
                TrialGrade.run_trial_id, TrialGrade.grading_job_id, TrialGrade.reward
            )
            .join(Trial, Trial.trial_id == TrialGrade.grade_trial_id)
            .join(JobSubmission, JobSubmission.job_id == TrialGrade.grading_job_id)
            .where(
                TrialGrade.run_trial_id.in_(roots),
                TrialGrade.reward.is_not(None),
                job_visible_to(principal),
                trial_visible_to(principal),
            )
            # A run's first and second grade are its first and second submitted.
            .order_by(
                TrialGrade.submitted_at.asc().nulls_last(), TrialGrade.grade_trial_id
            )
        )
    ).all()
    selectors = await judge_selectors_for_jobs(
        session, {r.grading_job_id for r in rows}
    )
    # Members store each run group's row id; the document and the page key it shorter.
    keys = config_keys(
        (
            await session.scalars(
                sa.select(AnalyzeBoardConfig.config_key).where(
                    AnalyzeBoardConfig.board_id == board_id
                )
            )
        ).all()
    )
    # Two model groups of one model may hold one run, so a run maps to every group.
    configs: dict[UUID, set[str]] = defaultdict(set)
    for run, config in await session.execute(
        sa.select(TrialOutcome.root_trial_id, AnalyzeBoardTrial.config_key)
        .join(TrialOutcome, TrialOutcome.trial_id == AnalyzeBoardTrial.trial_id)
        .where(AnalyzeBoardTrial.board_id == board_id)
    ):
        configs[run].add(keys.get(config, config))
    return summarize(
        [
            (r.run_trial_id, judge_label(selectors.get(r.grading_job_id)), r.reward)
            for r in rows
        ],
        configs,
    )
