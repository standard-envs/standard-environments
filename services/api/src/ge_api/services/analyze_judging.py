"""How a board's runs were judged, as one viewer may read it: each judge's grades, how
two judges agree on the runs both graded, a judge against itself on runs it graded more
than once, Fleiss' kappa over runs three or more judges graded, and which run groups
carry that data. Read from `trial_grades`, every grade, counted and additional."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any
from uuid import UUID

import numpy as np
import sqlalchemy as sa
from scipy import stats as scipy_stats
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeBoardConfig,
    AnalyzeBoardTrial,
    JobSubmission,
    Task,
    Trial,
    TrialGrade,
    TrialOutcome,
)
from ge_api.schemas import JudgeSelectorsRead
from ge_api.services.agent_receipts import held_by_a_round
from ge_api.services.analyze_cells import config_keys
from ge_api.services.analyze_statistics import levels, reaches
from ge_api.services.evaluation_config import (
    TASK_DEFAULT,
    judge_model_identity,
    judge_model_unnamed,
)
from ge_api.services.jobs import judge_selectors_for_jobs
from ge_api.services.reward_rules import reward_rows
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.visibility import trial_visible_to
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal
from ge_core.reward_map import RewardMapRow

#: The label of a grade whose job named no judge: a deterministic grader.
NO_JUDGE = "no judge"
#: The reward at which Fleiss' kappa reads a grade as a pass, the board's default line.
PASS_LINE = 0.5


@dataclass(frozen=True, slots=True)
class ComparableGrade:
    """One grade with run lineage, task version, and scoring contract for pairing."""

    run_trial_id: UUID
    grade_trial_id: UUID
    grading_job_id: UUID
    judge: str | None
    reward: float | None
    status: str
    task_id: UUID | None
    task_digest: str | None
    task_version: int | None
    scoring_contract: RewardMapRow | None
    retry_of_trial_id: UUID | None
    source_agent_job_id: UUID | None
    retained_output_ref: str | None
    source_evidence_digest: str | None


def judge_label(selectors: JudgeSelectorsRead | None) -> str:
    """A judge as its job's launch snapshot names it: backend, model and effort."""
    if selectors is None:
        return NO_JUDGE
    parts = [selectors.backend, selectors.model, selectors.effort]
    return " ".join(p for p in parts if p)


def counted_judge_label(selectors: JudgeSelectorsRead | None) -> str:
    """The judge Analyze counts a grade under: its model and recorded effort, whatever
    route reached it; a judge the registry cannot resolve keeps its `judge_label`."""
    # Review (STA-1230): the ticket keeps no recorded effort apart from `medium`,
    # though campaigns' `_judge_key` fills the default level.
    if selectors is not None:
        model = judge_model_identity(selectors.backend, selectors.model)
        if isinstance(model, str):
            return " ".join(p for p in (model, selectors.effort) if p)
    return judge_label(selectors)


def named_judge_label(selectors: JudgeSelectorsRead | None) -> str | None:
    """A named judge configuration, or None for deterministic or unnamed judges."""
    if selectors is None:
        return None
    backend = (selectors.backend or "").strip()
    if not backend or backend == TASK_DEFAULT:
        return None
    model = (selectors.model or "").strip()
    env = {"REWARDKIT_JUDGE": backend, **({"REWARDKIT_MODEL": model} if model else {})}
    if judge_model_unnamed(env):
        return None
    label = counted_judge_label(selectors).strip()
    return None if not label or label == NO_JUDGE else label


def _correlation(xs: Sequence[float], ys: Sequence[float]) -> dict[str, float | None]:
    """Pearson r and Spearman rho of paired values, none under three pairs or when one
    side holds one value, where neither is defined."""
    if len(xs) < 3:
        return {"r": None, "rho": None}
    ranked = levels(np.array([xs, ys]))
    if not ranked.any(axis=1).all():
        return {"r": None, "rho": None}
    return {
        "r": float(scipy_stats.pearsonr(xs, ys).statistic),
        "rho": float(scipy_stats.spearmanr(*ranked).statistic),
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


type _ComparableKey = tuple[UUID, UUID, UUID, str, int, RewardMapRow]


def _evidence_parts(grade: ComparableGrade) -> tuple[str | None, str | None] | None:
    """Split retained evidence into `(tree_ref, local_digest)`, or None on conflict."""
    tree_ref = (grade.retained_output_ref or "").strip() or None
    local_digest: str | None = None
    if digest := (grade.source_evidence_digest or "").strip() or None:
        if digest.startswith("cas:"):
            if tree_ref is not None and tree_ref != digest:
                return None
            tree_ref = digest
        else:
            local_digest = digest
    return tree_ref, local_digest


def _score(grade: Any) -> float | None:
    """The score a grade row gave: its reward when its status is scored, else None."""
    return grade.reward if grade.status == RewardStatus.SCORED.value else None


def _comparable_key(grade: ComparableGrade) -> _ComparableKey | None:
    """The comparable run identity for *grade*, or None when unusable or unproven."""
    task_digest = (grade.task_digest or "").strip() or None
    score = _score(grade)
    if (
        score is None
        or not math.isfinite(score)
        or not grade.judge
        or not grade.judge.strip()
        or grade.judge == NO_JUDGE
        or grade.task_id is None
        or task_digest is None
        or grade.task_version is None
        or grade.scoring_contract is None
    ):
        return None
    if grade.grade_trial_id == grade.run_trial_id:
        source_job = grade.source_agent_job_id or grade.grading_job_id
    else:
        if grade.retry_of_trial_id is None or grade.source_agent_job_id is None:
            return None
        source_job = grade.source_agent_job_id
    if _evidence_parts(grade) is None:
        return None
    return (
        grade.run_trial_id,
        source_job,
        grade.task_id,
        task_digest,
        grade.task_version,
        grade.scoring_contract,
    )


def _pair_reference_metrics(
    pairs: Sequence[tuple[float, float]], threshold: float
) -> dict[str, Any]:
    """ROC-AUC, precision, and recall of candidate scores against reference verdicts."""
    pos_scores = [cand for ref, cand in pairs if reaches(ref, threshold)]
    neg_scores = [cand for ref, cand in pairs if not reaches(ref, threshold)]
    n_pos, n_neg = len(pos_scores), len(neg_scores)
    tp = int(reaches(pos_scores, threshold).sum())
    fp = int(reaches(neg_scores, threshold).sum())
    fn = n_pos - tp
    roc_auc: float | None = None
    if n_pos > 0 and n_neg > 0:
        [ranked] = levels(np.array([pos_scores + neg_scores]))
        u = float(
            scipy_stats.mannwhitneyu(
                ranked[:n_pos],
                ranked[n_pos:],
                alternative="two-sided",
                method="asymptotic",
            ).statistic
        )
        roc_auc = u / (n_pos * n_neg)
    return {
        "runs": len(pairs),
        "reference_positive": n_pos,
        "reference_negative": n_neg,
        "roc_auc": roc_auc,
        "precision": tp / (tp + fp) if (tp + fp) > 0 else None,
        "recall": tp / (tp + fn) if (tp + fn) > 0 else None,
    }


def reference_agreement(
    grades: Sequence[ComparableGrade], *, threshold: float = PASS_LINE
) -> list[dict[str, Any]]:
    """Agreement of each named judge against each named reference on comparable runs."""
    by_key: dict[_ComparableKey, dict[str, list[ComparableGrade]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for grade in grades:
        if (key := _comparable_key(grade)) is None or grade.judge is None:
            continue
        by_key[key][grade.judge].append(grade)
    judges = sorted({judge for group in by_key.values() for judge in group})
    out: list[dict[str, Any]] = []
    for ref in judges:
        candidates: list[dict[str, Any]] = []
        for cand in judges:
            if cand == ref:
                continue
            pairs: list[tuple[float, float]] = []
            for group in by_key.values():
                if ref not in group or cand not in group:
                    continue
                ref_rows, cand_rows = group[ref], group[cand]
                parts = [_evidence_parts(row) for row in (*ref_rows, *cand_rows)]
                if any(part is None for part in parts):
                    continue
                tree_refs = {part[0] for part in parts if part and part[0] is not None}
                local_digests = {
                    part[1] for part in parts if part and part[1] is not None
                }
                if len(tree_refs) > 1 or len(local_digests) > 1:
                    continue
                ref_mean = sum(
                    r.reward for r in ref_rows if r.reward is not None
                ) / len(ref_rows)
                cand_mean = sum(
                    r.reward for r in cand_rows if r.reward is not None
                ) / len(cand_rows)
                pairs.append((ref_mean, cand_mean))
            if pairs:
                candidates.append(
                    {"judge": cand} | _pair_reference_metrics(pairs, threshold)
                )
        if candidates:
            out.append(
                {
                    "reference": ref,
                    "threshold": threshold,
                    "candidates": candidates,
                }
            )
    return out


def summarize(
    grades: Sequence[tuple[UUID, str, float]],
    configs: Mapping[UUID, Collection[str]],
    *,
    comparable: Sequence[ComparableGrade] | None = None,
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
                "same": sum(not levels(np.array([g])).any() for g in again)
                / len(again),
            }
            | _correlation([g[0] for g in again], [g[1] for g in again])
        )
    many = [r for r in by_run.values() if len(r) >= 3]
    # Fleiss' kappa needs the same number of verdicts per run, not the same judges
    # (Fleiss 1971 lets raters differ between subjects), so a run with more keeps its
    # first `width` by name. On the 2026-11-04 production copy no run had three judges.
    width = min((len(r) for r in many), default=0)
    verdicts = [
        [bool(reaches(sum(r[j]) / len(r[j]), PASS_LINE)) for j in sorted(r)[:width]]
        for r in many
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
        "reference_agreement": (
            reference_agreement(comparable) if comparable is not None else []
        ),
    }


async def _legacy_root_source_jobs(
    session: AsyncSession, root_ids: Collection[UUID]
) -> dict[UUID, UUID]:
    """Resolve source agent jobs for legacy regrades whose own column is NULL."""
    if not root_ids:
        return {}
    rows = await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            JobSubmission.source_agent_job_id,
        )
        .outerjoin(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(Trial.trial_id == sa.any_(uuid_array(list(root_ids))))
    )
    resolved: dict[UUID, UUID] = {}
    for trial_id, job_id, source_agent_job_id in rows:
        if (source_job := source_agent_job_id or job_id) is not None:
            resolved[trial_id] = source_job
    return resolved


# Review (`Sequence[Any]` hides the row shape from mypy) does not hold: a `Row[Any]`
# column read is typed `Any` too (SQLAlchemy 2.0.52), so no check was lost.
async def visible_grades(
    session: AsyncSession, principal: Principal, trial_ids: Sequence[UUID]
) -> Sequence[Any]:
    """Every grade of the trials' runs *principal* may read, null rewards included, but
    of no run a retry replaced, in one statement: roots, grades and access agree."""
    if not trial_ids:
        return []
    # Join distinct roots instead of `= ANY(array(roots))`, which PG estimated at
    # 10 rows and nested-looped against every visible trial (STA-949).
    roots_query = (
        sa.select(TrialOutcome.root_trial_id)
        .where(
            TrialOutcome.trial_id == sa.any_(uuid_array(list(trial_ids))),
            held_by_a_round(),
        )
        .distinct()
    )
    if principal.is_admin:
        # Preserve the original subquery and skip unused candidates for admins.
        roots: Any = roots_query.subquery("grade_roots")
        candidates: Any = None
    else:
        # Limit sharing to the grading and trial jobs, one CTE over the one roots CTE:
        # each access rule reads it, and inlined it was rebuilt for each (STA-1351).
        roots = roots_query.cte("grade_roots")
        cand_grade = aliased(TrialGrade, name="candidate_grade")
        cand_trial = aliased(Trial, name="candidate_grade_trial")
        candidate_jobs = sa.union(
            sa.select(cand_grade.grading_job_id.label("job_id"))
            .select_from(cand_grade)
            .join(roots, roots.c.root_trial_id == cand_grade.run_trial_id),
            sa.select(cand_trial.job_id.label("job_id"))
            .select_from(cand_grade)
            .join(roots, roots.c.root_trial_id == cand_grade.run_trial_id)
            .join(cand_trial, cand_trial.trial_id == cand_grade.grade_trial_id)
            .where(cand_trial.job_id.is_not(None)),
        ).cte("grade_candidates")
        candidates = sa.select(candidate_jobs.c.job_id)
    # Fence each visibility lookup by grade PK so PG probes only candidate grades,
    # staying immune to generic plans and avoiding full job/trial scans (STA-949).
    visible_trial = (
        sa.select(Trial.task_id, Trial.task_digest)
        .where(
            Trial.trial_id == TrialGrade.grade_trial_id,
            trial_visible_to(principal, candidate_job_ids=candidates),
        )
        .correlate(TrialGrade)
        .offset(0)
        .lateral("visible_trial")
    )
    visible_job = (
        sa.select(
            JobSubmission.retry_of_trial_id,
            JobSubmission.source_agent_job_id,
            JobSubmission.retained_output_ref,
            JobSubmission.source_evidence_digest,
        )
        .where(
            JobSubmission.job_id == TrialGrade.grading_job_id,
            job_visible_to(principal, candidate_job_ids=candidates),
        )
        .correlate(TrialGrade)
        .offset(0)
        .lateral("visible_job")
    )
    # Alias Task so `trial_visible_to` subqueries never auto-correlate with this join.
    grade_task = aliased(Task)
    return (
        await session.execute(
            sa.select(
                TrialGrade.run_trial_id,
                TrialGrade.grade_trial_id,
                TrialGrade.grading_job_id,
                TrialGrade.reward,
                TrialGrade.status,
                visible_trial.c.task_id,
                visible_trial.c.task_digest,
                grade_task.version.label("task_version"),
                grade_task.digest.label("task_row_digest"),
                visible_job.c.retry_of_trial_id,
                visible_job.c.source_agent_job_id,
                visible_job.c.retained_output_ref,
                visible_job.c.source_evidence_digest,
            )
            .join(roots, roots.c.root_trial_id == TrialGrade.run_trial_id)
            .join(visible_trial, sa.true())
            .join(visible_job, sa.true())
            .outerjoin(grade_task, grade_task.task_id == visible_trial.c.task_id)
            # A run's first and second grade are its first and second submitted.
            .order_by(
                TrialGrade.submitted_at.asc().nulls_last(), TrialGrade.grade_trial_id
            )
        )
    ).all()


def scored_grades(grades: Sequence[Any]) -> list[Any]:
    """The `visible_grades` rows that gave a score, which both grader cards count."""
    return [g for g in grades if _score(g) is not None]


async def board_judging(
    session: AsyncSession, board_id: UUID, grades: Sequence[Any]
) -> dict[str, Any]:
    """The judging summary of a board's runs over `visible_grades`' rows that gave a
    score, so any other grade names no judge, source or contract."""
    rows = scored_grades(grades)
    selectors = await judge_selectors_for_jobs(
        session, {r.grading_job_id for r in rows}
    )
    named_by_job = {job_id: named_judge_label(sel) for job_id, sel in selectors.items()}
    judges_per_run: dict[UUID, set[str]] = defaultdict(set)
    for r in rows:
        if (named := named_by_job.get(r.grading_job_id)) is not None:
            judges_per_run[r.run_trial_id].add(named)
    multi_judge_runs = {run for run, js in judges_per_run.items() if len(js) >= 2}
    # Review (local): TrialGrade.grade_trial_id is the primary key of trial_grades, so
    # at most one row per run_trial_id can satisfy grade_trial_id == run_trial_id.
    root_sources = {
        r.run_trial_id: r.source_agent_job_id or r.grading_job_id
        for r in rows
        if r.grade_trial_id == r.run_trial_id
    }
    missing_roots = {
        r.run_trial_id
        for r in rows
        if r.run_trial_id in multi_judge_runs
        and r.grade_trial_id != r.run_trial_id
        and r.retry_of_trial_id is not None
        and r.source_agent_job_id is None
        and r.run_trial_id not in root_sources
    }
    if missing_roots:
        root_sources |= await _legacy_root_source_jobs(session, missing_roots)
    contracts = (
        await reward_rows(
            session,
            {
                r.task_id
                for r in rows
                if r.run_trial_id in multi_judge_runs
                and r.task_id is not None
                and r.task_version is not None
            },
        )
        if multi_judge_runs
        else {}
    )
    comparable = [
        ComparableGrade(
            run_trial_id=r.run_trial_id,
            grade_trial_id=r.grade_trial_id,
            grading_job_id=r.grading_job_id,
            judge=named_by_job.get(r.grading_job_id),
            reward=r.reward,
            status=r.status,
            task_id=r.task_id,
            task_digest=(r.task_digest or r.task_row_digest or "").strip() or None,
            task_version=r.task_version,
            scoring_contract=(
                contracts.get(r.task_id)
                if r.task_id is not None and r.task_version is not None
                else None
            ),
            retry_of_trial_id=r.retry_of_trial_id,
            source_agent_job_id=(
                r.source_agent_job_id
                if r.source_agent_job_id is not None
                else (
                    None
                    if r.grade_trial_id == r.run_trial_id
                    else root_sources.get(r.run_trial_id)
                )
            ),
            retained_output_ref=r.retained_output_ref,
            source_evidence_digest=r.source_evidence_digest,
        )
        for r in rows
        if r.run_trial_id in multi_judge_runs
    ]
    return summarize(
        [
            (
                r.run_trial_id,
                counted_judge_label(selectors.get(r.grading_job_id)),
                r.reward,
            )
            for r in rows
        ],
        await run_configs(session, board_id),
        comparable=comparable,
    )


async def run_configs(
    session: AsyncSession, board_id: UUID, *where: sa.ColumnElement[bool]
) -> dict[UUID, set[str]]:
    """Each run (regrade root) the board counts, *where* it holds, with the run groups
    holding it, keyed as the document keys them."""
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
        .where(AnalyzeBoardTrial.board_id == board_id, *where)
    ):
        configs[run].add(keys.get(config, config))
    return configs
