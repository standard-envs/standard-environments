"""A comparison's measured verdict: per-task means from scored attempts, each sibling
paired against the first group once every job is done, with no model in the loop."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import numpy as np
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import IssueState, MeasuredVerdict
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Analysis,
    ComparisonAsk,
    ComparisonOrigin,
    ComparisonVerdict,
    ImprovementIssue,
    RunGroup,
    RunGroupAttemptExecution,
    Trial,
    TrialMetricValue,
    TrialOutcome,
)
from ge_api.schemas import ComparisonOriginRequest
from ge_api.services.analyses import analysis_facts
from ge_api.services.analyze_statistics import family_p, holm, pair, reaches
from ge_api.services.improvement_issues import readable_issue_on
from ge_api.services.lock_order import LockOrderError, lock_families, reach
from ge_api.services.metric_registry import (
    PASS_MEASURE,
    REWARD_MEASURE,
    STORED_METRICS,
    VERDICT_MEASURES,
    VERDICT_PASS_LINE,
    Direction,
    VerdictMeasure,
)
from ge_api.services.run_group_settlement import unsettled
from ge_core.ports.identity import Principal

logger = logging.getLogger(__name__)

#: The false-positive rate a verdict accepts, matching the paired 95% interval.
ALPHA = 0.05
#: A task's trial values, by measure, then group, then task family.
TrialValues = dict[str, dict[UUID, dict[str, list[float]]]]


def _called(
    row: Mapping[str, Any], adjusted: float, better: Direction
) -> MeasuredVerdict:
    """One pair's verdict: the interval decides, held to the Holm-adjusted p."""
    low, high = row["ci_low"], row["ci_high"]
    if low is None or high is None or adjusted >= ALPHA:
        return MeasuredVerdict.NO_CHANGE
    # Review (PR 4310), shown invalid: equal gaps are not left at no change for want of
    # an interval. They store a zero-width one, so the sign test's p decides (six equal
    # gaps give Improved at 0.031), and `_read` blanks it after the verdict is stored.
    if low <= 0 <= high and low != high:
        return MeasuredVerdict.NO_CHANGE
    gained = row["delta"] > 0 if better == "higher" else row["delta"] < 0
    return MeasuredVerdict.IMPROVED if gained else MeasuredVerdict.REGRESSED


def _no_numbers(
    measure: str, group: UUID, baseline: UUID, tasks: int
) -> dict[str, Any]:
    """The row of a sibling with under two shared tasks on *measure*."""
    return {
        "group_id": group,
        "measure": measure,
        "baseline_group_id": baseline,
        "verdict": MeasuredVerdict.TOO_FEW,
        "tasks": tasks,
        "delta": None,
        "ci_low": None,
        "ci_high": None,
        "mde": None,
        "wins": None,
        "losses": None,
        "p_holm": None,
    }


def _measure_rows(
    measure: VerdictMeasure,
    groups: Sequence[UUID],
    means: Mapping[UUID, Mapping[str, float]],
) -> list[dict[str, Any]]:
    """Each sibling of *groups* against the first on one measure, Holm-adjusted."""
    baseline, *siblings = groups
    keyed = {str(group): means.get(group, {}) for group in groups}
    paired = {
        group: row
        for group in siblings
        if (row := pair(str(group), str(baseline), keyed)) is not None
    }
    adjusted = dict(
        zip(paired, holm([family_p(row) for row in paired.values()]), strict=True)
    )
    rows = []
    for group in siblings:
        row = paired.get(group)
        if row is None:
            shared = set(keyed[str(group)]) & set(keyed[str(baseline)])
            rows.append(_no_numbers(measure.key, group, baseline, len(shared)))
            continue
        rows.append(
            {
                **_no_numbers(measure.key, group, baseline, row["n"]),
                "verdict": _called(row, adjusted[group], measure.direction),
                "delta": row["delta"],
                "ci_low": row["ci_low"],
                "ci_high": row["ci_high"],
                "mde": row["mde"],
                "wins": row["wins"],
                "losses": row["losses"],
                "p_holm": adjusted[group],
            }
        )
    return rows


def verdict_rows(
    groups: Sequence[UUID],
    means: Mapping[str, Mapping[UUID, Mapping[str, float]]],
    measures: Sequence[VerdictMeasure] = VERDICT_MEASURES,
) -> list[dict[str, Any]]:
    """Every sibling's row on every measure, the first of *groups* the baseline."""
    return [
        row
        for measure in measures
        for row in _measure_rows(measure, groups, means.get(measure.key, {}))
    ]


def _means(values: TrialValues) -> dict[str, dict[UUID, dict[str, float]]]:
    """Per-task means of each measure, and the pass line's share from the rewards."""
    means = {
        measure: {
            group: {task: float(np.mean(found)) for task, found in tasks.items()}
            for group, tasks in groups.items()
        }
        for measure, groups in values.items()
    }
    means[PASS_MEASURE.key] = {
        group: {
            task: float(np.mean(reaches(found, VERDICT_PASS_LINE)))
            for task, found in tasks.items()
        }
        for group, tasks in values.get(REWARD_MEASURE.key, {}).items()
    }
    return means


def _scored(group_ids: Sequence[UUID], *columns: Any) -> sa.Select[Any]:
    """*columns* over the groups' authoritative scored attempts; a retry's replaced
    trial never counts, and a regrade counts through the run it regraded."""
    jobs = (
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.job_id)
        .where(RunGroupAttemptExecution.group_id == sa.any_(uuid_array(group_ids)))
        .distinct()
        .subquery()
    )
    replaced = sa.select(RunGroupAttemptExecution.replaces_trial_id).where(
        RunGroupAttemptExecution.group_id == sa.any_(uuid_array(group_ids)),
        RunGroupAttemptExecution.replaces_trial_id.is_not(None),
    )
    return (
        sa.select(
            jobs.c.group_id,
            (TrialOutcome.task_org + "/" + TrialOutcome.task_name).label("task"),
            *columns,
        )
        .select_from(jobs)
        .join(Trial, Trial.job_id == jobs.c.job_id)
        .join(TrialOutcome, TrialOutcome.root_trial_id == Trial.trial_id)
        .where(
            TrialOutcome.authoritative,
            TrialOutcome.outcome_class == "scored",
            TrialOutcome.score_reward.is_not(None),
            Trial.trial_id.not_in(replaced),
        )
    )


async def _trial_values(
    session: AsyncSession, group_ids: Sequence[UUID]
) -> TrialValues:
    """Every scored attempt's reward and verdict metrics, by measure, group and task."""
    values: TrialValues = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    rewards = await session.execute(_scored(group_ids, TrialOutcome.score_reward))
    for group, task, reward in rewards:
        values[REWARD_MEASURE.key][group][task].append(reward)
    keys = [row.key for row in STORED_METRICS if row.verdict]
    run_keys = [row.key for row in STORED_METRICS if row.verdict and not row.graded]
    # A regrade's run metrics are its run's, its graded ones its own, as on the board.
    metrics = await session.execute(
        _scored(group_ids, TrialMetricValue.metric_key, TrialMetricValue.value).join(
            TrialMetricValue,
            sa.and_(
                TrialMetricValue.complete,
                TrialMetricValue.metric_key.in_(keys),
                TrialMetricValue.trial_id
                == sa.case(
                    (
                        TrialMetricValue.metric_key.in_(run_keys),
                        TrialOutcome.root_trial_id,
                    ),
                    else_=TrialOutcome.trial_id,
                ),
            ),
        )
    )
    for group, task, key, value in metrics:
        values[key][group][task].append(value)
    return values


async def _siblings(session: AsyncSession, comparison_id: UUID) -> list[UUID]:
    """The comparison's groups in launch order, which `<key>:<i>` keys spell."""
    return list(
        await session.scalars(
            sa.select(RunGroup.group_id)
            .where(RunGroup.comparison_id == comparison_id)
            .order_by(RunGroup.idempotency_key)
        )
    )


async def _readable_origin(
    session: AsyncSession,
    principal: Principal,
    group: RunGroup,
    origin: ComparisonOriginRequest,
) -> tuple[UUID | None, UUID | None]:
    """The analysis and issue of *origin* its launcher reads, the issue only on this
    run's own benchmark; anything else is left out and the launch goes ahead."""
    # Review note (Codex, PR 1368): an analysis is not held to this run's benchmark. The
    # app only links a report from its own benchmark's Analyze, so only a hand-edited
    # URL differs, and `_by_origin` still shows the numbers only to a reader of both.
    analysis = (
        await session.get(Analysis, origin.analysis_id) if origin.analysis_id else None
    )
    reads_analysis = (
        analysis is not None
        and analysis.analysis_id
        in (await analysis_facts(session, [analysis], principal)).readable
    )
    # Review note (Codex, PR 1368): reading the issue is enough, on purpose. Its state
    # is one value for all the benchmark's readers, and any reader's filed analysis
    # already moves it (`analysis_findings.py`); a measured comparison adds no power.
    reads_issue = origin.issue_id is not None and await readable_issue_on(
        session,
        principal,
        origin.issue_id,
        custom_benchmark_id=group.custom_benchmark_id,
        dataset_id=group.dataset_id,
    )
    return (
        origin.analysis_id if reads_analysis else None,
        origin.issue_id if reads_issue else None,
    )


async def record_origin(
    session: AsyncSession,
    principal: Principal,
    comparison_id: UUID,
    baseline: RunGroup,
    origin: ComparisonOriginRequest | None,
    rerun_of: UUID | None,
) -> None:
    """Link a new comparison to what it tests; a rerun keeps its source's link. A
    comparison with neither an analysis nor an issue behind it holds no row."""
    analysis_id, issue_id = None, None
    if rerun_of is not None:
        source = await session.get(ComparisonOrigin, rerun_of)
        if source is not None:
            analysis_id, issue_id = source.analysis_id, source.issue_id
    elif origin is not None:
        analysis_id, issue_id = await _readable_origin(
            session, principal, baseline, origin
        )
    if analysis_id is None and issue_id is None:
        return
    session.add(
        ComparisonOrigin(
            comparison_id=comparison_id,
            baseline_group_id=baseline.group_id,
            analysis_id=analysis_id,
            issue_id=issue_id,
        )
    )
    await session.flush()


async def _superseded(
    session: AsyncSession, comparison_id: UUID, issue_id: UUID, launched: datetime
) -> bool:
    """Whether a later comparison tests this issue, so a regrade of this one, which
    recomputes old scores, leaves the issue's state to the later result."""
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    ComparisonOrigin.issue_id == issue_id,
                    ComparisonOrigin.comparison_id != comparison_id,
                    ComparisonOrigin.baseline_group_id == RunGroup.group_id,
                    RunGroup.created_at > launched,
                )
            )
        )
    )


async def _move_issue(
    session: AsyncSession,
    comparison_id: UUID,
    rows: Sequence[Mapping[str, Any]],
    scored: int,
) -> None:
    """Resolve the issue on mean reward if every counted sibling gained, else open it. A
    sibling short of the baseline's scored tasks is not counted; it may hide a loss."""
    origin = (
        await session.execute(
            sa.select(ComparisonOrigin.issue_id, RunGroup.created_at)
            .join(RunGroup, RunGroup.group_id == ComparisonOrigin.baseline_group_id)
            .where(ComparisonOrigin.comparison_id == comparison_id)
        )
    ).one_or_none()
    # Review note (Codex, PR 1368): a short sibling speaks for itself alone, so it does
    # not block a full one's result, and the baseline is not held to it: a baseline
    # failure says nothing about the change. Stricter is a new rule on moving an issue.
    said = {
        row["verdict"]
        for row in rows
        if row["measure"] == REWARD_MEASURE.key
        and row["verdict"] is not MeasuredVerdict.TOO_FEW
        and row["tasks"] >= scored
    }
    if origin is None or origin.issue_id is None or not said:
        return
    if await _superseded(session, comparison_id, origin.issue_id, origin.created_at):
        return
    reach(session, "issues")
    issue = await session.get(ImprovementIssue, origin.issue_id, with_for_update=True)
    if issue is None or issue.state == IssueState.DISMISSED:
        return
    gained = said == {MeasuredVerdict.IMPROVED}
    issue.state = IssueState.RESOLVED if gained else IssueState.OPEN


async def _stored(session: AsyncSession, comparison_id: UUID) -> Sequence[sa.Row[Any]]:
    """The comparison's stored rows as (group, measure, baseline, verdict, tasks)."""
    stored = await session.execute(
        sa.select(
            ComparisonVerdict.group_id,
            ComparisonVerdict.measure,
            ComparisonVerdict.baseline_group_id,
            ComparisonVerdict.verdict,
            ComparisonVerdict.tasks,
        ).where(ComparisonVerdict.comparison_id == comparison_id)
    )
    return stored.all()


def _checked_groups(
    rows: Sequence[Mapping[str, Any]], stored: Sequence[sa.Row[Any]]
) -> set[UUID]:
    """The groups Postgres FK-checks on upserting *rows*: both of a row whose key is not
    stored or whose stored baseline differs, none of a row rewriting a stored key."""
    baselines = {(group, measure): base for group, measure, base, _, _ in stored}
    return {
        group
        for row in rows
        if baselines.get((row["group_id"], row["measure"])) != row["baseline_group_id"]
        for group in (row["group_id"], row["baseline_group_id"])
    }


async def _key_share_groups(
    session: AsyncSession, groups: Collection[UUID], *, nowait: bool = False
) -> None:
    """Key-share *groups* in id order, as a verdict insert's FK check does; *nowait*
    fails on a FOR UPDATE holder instead of waiting."""
    await session.execute(
        sa.select(RunGroup.group_id)
        .where(RunGroup.group_id == sa.any_(uuid_array(sorted(groups))))
        .order_by(RunGroup.group_id)
        .with_for_update(read=True, key_share=True, nowait=nowait)
    )


async def measure_comparison(
    session: AsyncSession, comparison_id: UUID, *, nowait: bool = False
) -> bool:
    """Write a settled comparison's verdicts in place, moving its issue if the result
    changed; False while a job is still going. *nowait*: see `_key_share_groups`."""
    groups = await _siblings(session, comparison_id)
    # Review note (PR 1368): settled means ingested. `unsettled` reads public status,
    # final only after `ingest_job_result` commits; `terminal_status` lands earlier.
    if len(groups) < 2 or await unsettled(session, groups):
        return False
    means = _means(await _trial_values(session, groups))
    rows = verdict_rows(groups, means)
    result = {
        (row["group_id"], str(row["verdict"]), row["tasks"])
        for row in rows
        if row["measure"] == REWARD_MEASURE.key
    }
    stored = await _stored(session, comparison_id)
    changed = result != {
        (group, str(verdict), tasks)
        for group, measure, _, verdict, tasks in stored
        if measure == REWARD_MEASURE.key
    }
    # Lock only the groups the upsert FK-checks; a rewrite of stored keys checks none.
    # Rows another drain deletes after the read leave the set empty: the window is open.
    if nowait and (checked := _checked_groups(rows, stored)):
        await _key_share_groups(session, checked, nowait=True)
    statement = insert(ComparisonVerdict).values(
        [{**row, "comparison_id": comparison_id} for row in rows]
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[
                ComparisonVerdict.comparison_id,
                ComparisonVerdict.group_id,
                ComparisonVerdict.measure,
            ],
            set_={
                name: statement.excluded[name]
                for name in rows[0]
                if name not in ("group_id", "measure")
            }
            | {"computed_at": sa.func.now()},
        )
    )
    if changed:
        baseline_tasks = means.get(REWARD_MEASURE.key, {}).get(groups[0], {})
        await _move_issue(session, comparison_id, rows, len(baseline_tasks))
    return True


# Review finding shown invalid (no high-cardinality test): the automatic retry bind test
# drains through this lookup and fails if either id list binds one parameter per id;
# the verdict tests that failed if it found nothing were deleted in STA-107.
async def _comparisons_of(
    session: AsyncSession, job_ids: Collection[UUID]
) -> list[UUID]:
    """The comparisons *job_ids* belong to, a regrade's through the run it regraded."""
    ids = list(job_ids)
    regraded = sa.select(TrialOutcome.root_agent_job_id).where(
        TrialOutcome.job_id == sa.any_(uuid_array(ids)),
        TrialOutcome.root_agent_job_id.is_not(None),
    )
    found = await session.scalars(
        sa.select(RunGroup.comparison_id)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.group_id == RunGroup.group_id,
        )
        .where(
            RunGroup.comparison_id.is_not(None),
            sa.or_(
                RunGroupAttemptExecution.job_id == sa.any_(uuid_array(ids)),
                RunGroupAttemptExecution.job_id.in_(regraded),
            ),
        )
        .distinct()
    )
    return sorted(id_ for id_ in found if id_ is not None)


async def ask_for_comparisons(
    session: AsyncSession,
    job_ids: Collection[UUID] = (),
    comparison_ids: Collection[UUID] = (),
) -> None:
    """Keep these jobs' or comparisons' measure for the worker, in the caller's commit;
    a failed insert fails that commit, so no event is acknowledged with no ask."""
    await session.execute(
        sa.insert(ComparisonAsk).values(
            job_ids=uuid_array(job_ids), comparison_ids=uuid_array(comparison_ids)
        )
    )


async def ask_after_settlement(
    session: AsyncSession, job_ids: Collection[UUID]
) -> None:
    """Ask for the comparisons of *job_ids* on a retry decision or cancel, which may
    change no status and reach no score event; a job in no comparison writes no ask."""
    if comparisons := await _comparisons_of(session, job_ids):
        await ask_for_comparisons(session, comparison_ids=comparisons)


async def measure_owed(
    session: AsyncSession, job_ids: Collection[UUID], comparison_ids: Collection[UUID]
) -> list[UUID]:
    """Measure these comparisons and those of *job_ids*, each in a savepoint of its own;
    returns the ids that failed, which keep their older rows."""
    # Local: the run-ends module reaches this one through the boards. Review finding
    # shown invalid (move `run_families`): `score_projection` defers its `run_ends`
    # imports the same way.
    from ge_api.services.run_ends import run_families

    found = await _comparisons_of(session, job_ids) if job_ids else []
    owed = sorted({*comparison_ids, *found})
    # Review finding shown invalid (batch `_siblings`): `measure_comparison` reads it
    # again per comparison, and no baseline shows a delay on this path.
    groups = {group for owed_id in owed for group in await _siblings(session, owed_id)}
    # Rows before families (`lock_order.STAGES`): a verdict insert key-shares its
    # groups, so an operator retry's FOR UPDATE on one waits here, before the families.
    await _key_share_groups(session, groups)
    # Locked first, so a score committing meanwhile is measured after, not before.
    await lock_families(session, await run_families(session, groups))
    failed: list[UUID] = []
    for comparison_id in owed:
        try:
            async with session.begin_nested():
                await measure_comparison(session, comparison_id)
        except LockOrderError:
            raise
        except Exception:
            logger.exception("comparison %s verdict failed", comparison_id)
            failed.append(comparison_id)
    return failed


async def follow_comparisons(session: AsyncSession, job_ids: Collection[UUID]) -> None:
    """The step `drain` runs after the campaigns', each comparison in a savepoint of its
    own; a failed one loses its rows and leaves an ask the worker measures again."""
    if not job_ids:
        return
    # Review note (PR 1368): a comparison fault never fails a score commit, as in
    # `follow_queued_jobs`; it leaves an ask, and a lost connection fails the commit.
    try:
        async with session.begin_nested():
            comparisons = await _comparisons_of(session, job_ids)
    except Exception as exc:
        logger.warning(
            "comparisons of %d jobs failed type=%s", len(job_ids), type(exc).__name__
        )
        await ask_for_comparisons(session, job_ids=job_ids)
        return
    # A new verdict row key-shares its groups, and waiting there on an operator retry
    # closes a cycle through this drain's families, so `nowait` fails it and asks.
    for comparison_id in comparisons:
        try:
            async with session.begin_nested():
                await measure_comparison(session, comparison_id, nowait=True)
        except LockOrderError:
            raise
        except Exception as exc:
            logger.warning(
                "comparison %s verdict failed type=%s",
                comparison_id,
                type(exc).__name__,
            )
            # Review note: a refused lock deletes the rows like any failed measure, on
            # purpose: the drain follows scores that just moved, so kept rows would show
            # stale verdicts until the ask re-measures.
            async with session.begin_nested():
                await session.execute(
                    sa.delete(ComparisonVerdict).where(
                        ComparisonVerdict.comparison_id == comparison_id
                    )
                )
            await ask_for_comparisons(session, comparison_ids=[comparison_id])


async def reconcile_comparisons(session: AsyncSession) -> int:
    """Measure every comparison with no verdict yet, as part of the campaign sweep, one
    commit each; a running one stays unmeasured. Returns how many it wrote."""
    # Review note: no per-sweep limit, on purpose. Production held 2 comparisons on
    # 2026-11-01, the slower read 317 ms, and each is measured once; a running one
    # costs one `unsettled` read a sweep. Add a limit only if a sweep is measured slow.
    missing = await session.scalars(
        sa.select(RunGroup.comparison_id)
        .where(
            RunGroup.comparison_id.is_not(None),
            ~sa.exists().where(
                ComparisonVerdict.comparison_id == RunGroup.comparison_id
            ),
        )
        .distinct()
    )
    measured = 0
    for comparison_id in sorted(id_ for id_ in missing if id_ is not None):
        try:
            measured += int(await measure_comparison(session, comparison_id))
            await session.commit()
        except Exception:
            logger.exception("comparison %s verdict failed", comparison_id)
            await session.rollback()
    return measured
