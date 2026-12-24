"""Saved review decisions, read back onto the trials and runs they judged."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import (
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    RunGroupTask,
    Trial,
    TrialGrade,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.schemas import (
    HumanPreferenceRead,
    HumanReviewLeaderRead,
    HumanReviewRunRead,
    TrialHumanReviewDecisionRead,
    TrialHumanReviewRead,
)
from ge_api.services.human_review_contract import (
    NEVER_REVIEWED,
    WAITING_ARTIFACT_CODES,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_group_visibility import (
    BoundViewer,
    bound_ids,
    bound_rows,
    viewer_statement,
)
from ge_api.services.task_access import QueryViewer
from ge_api.services.visibility import (
    job_readable_to,
    public_task_trial_clause,
    trial_visible_to,
)
from ge_cli_core.human_review import MachineResultRole
from ge_core.ports.identity import Principal


class Launch(NamedTuple):
    """A job's declared machine-result role, whether its launch kept a review, and
    whether a round can still take its output (not once preparation rules it out)."""

    role: MachineResultRole
    reviewed: bool
    open: bool


async def regrade_sources(
    session: AsyncSession, key: Any, keys: Collection[UUID]
) -> list[tuple[UUID, UUID, UUID | None]]:
    """Each regrade among *keys* and the run it grades, as `(key, trial_id, job_id)`,
    whoever reads it."""
    if not keys:
        return []
    run = aliased(Trial)
    return [
        (graded, trial, job)
        for graded, trial, job in await session.execute(
            sa.select(key, TrialGrade.run_trial_id, run.job_id)
            .select_from(Trial)
            .join(TrialGrade, TrialGrade.grade_trial_id == Trial.trial_id)
            .join(run, run.trial_id == TrialGrade.run_trial_id)
            .where(key.in_(list(keys)), TrialGrade.run_trial_id != Trial.trial_id)
        )
    ]


async def graded_runs(
    session: AsyncSession, principal: Principal | None, key: Any, keys: Collection[UUID]
) -> dict[UUID, tuple[UUID, UUID | None]]:
    """The run each regrade among *keys* grades, as `(trial_id, job_id)`, when the
    reader can open that run; a regrade joins no group, so it reads its run's launch."""
    rows = await regrade_sources(session, key, keys)
    if not rows:
        return {}
    # A grader who lost the run's grant keeps their grading, not the run's decisions.
    readable = trial_visible_to(principal) if principal else public_task_trial_clause()
    runs = await session.scalars(
        sa.select(Trial.trial_id).where(
            Trial.trial_id.in_({row[1] for row in rows}), readable
        )
    )
    opened = set(runs)
    return {graded: (trial, job) for graded, trial, job in rows if trial in opened}


async def machine_result_roles(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, Launch]:
    """What each job's launch declared for its machine result and its review; a job no
    run group launched has no entry."""
    if not job_ids:
        return {}
    membership = group_job_membership(job_ids=list(job_ids))
    rows = await session.execute(
        sa.select(
            membership.c.job_id,
            RunGroupTask.machine_result_role,
            # Review note: a launch keeping a review snapshot has one attempt per model;
            # `prepare_run_group` refuses any other, and production holds none
            # (2026-11-03), so the snapshot alone says the launch keeps a review.
            RunGroupTask.review_snapshot.is_not(None),
            sa.and_(
                JobSubmission.status.not_in(list(NEVER_REVIEWED)),
                JobSubmission.purged_at.is_(None),
            ),
        )
        .join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == membership.c.group_id,
                RunGroupTask.task_id == membership.c.task_id,
            ),
        )
        .join(JobSubmission, JobSubmission.job_id == membership.c.job_id)
    )
    launches = {job_id: Launch(*launch) for job_id, *launch in rows}
    closed = await _closed_runs(
        session,
        {job for job, launch in launches.items() if launch.reviewed and launch.open},
    )
    return {
        job: launch._replace(open=launch.open and job not in closed)
        for job, launch in launches.items()
    }


async def _closed_runs(session: AsyncSession, job_ids: Collection[UUID]) -> set[UUID]:
    """Jobs no round can take: superseded by a rerun (holding no slot now), or with
    every slot recorded unavailable for good by preparation after the job took it."""
    if not job_ids:
        return set()
    current = RunGroupAttemptCurrentExecution
    entry = (
        sa.func.jsonb_array_elements(HumanReviewCollection.coverage)
        .table_valued(sa.column("value", JSONB))
        .render_derived(name="entry")
    )
    reason = entry.c.value["reason"].astext
    final = (
        sa.select(1)
        .select_from(HumanReviewCollection)
        .join(entry, sa.true())
        .where(
            entry.c.value["slot_id"].astext == sa.cast(current.slot_id, sa.Text),
            HumanReviewCollection.updated_at >= current.updated_at,
            entry.c.value["state"].astext == "unavailable",
            sa.or_(reason.is_(None), reason.not_in(list(WAITING_ARTIFACT_CODES))),
        )
        .correlate(current)
        .exists()
    )
    slots = (
        sa.select(current.job_id, final.label("final"))
        .where(current.job_id.in_(list(job_ids)))
        .subquery()
    )
    rows = await session.execute(
        sa.select(slots.c.job_id, sa.func.bool_and(slots.c.final)).group_by(
            slots.c.job_id
        )
    )
    holding = {job: closed for job, closed in rows}
    return {job for job in job_ids if holding.get(job, True)}


def _saved_decisions(key: Any, keys: Collection[UUID]) -> sa.Select[Any]:
    """Each reviewer's current decision on every round holding one of *keys*' outputs
    in a version the reviewer showed, with whether it chose that output."""
    chosen = HumanReviewCandidate.candidate_id == sa.any_(
        HumanReviewDecision.selected_candidate_ids
    )
    shown = HumanReviewDecision.shown_task_ids
    return (
        sa.select(
            key.label("key"),
            HumanReviewPresentation.presentation_id,
            HumanReviewDecision.outcome,
            chosen.label("chosen"),
        )
        .select_from(HumanReviewSample)
        # Review note (2026-11-02): no index leads with candidates.sample_id; production
        # plans this join from presentations by their key (1.4 ms for a 50-run page,
        # EXPLAIN ANALYZE 2026-11-02), so an index waits for a measured slow read.
        .join(
            HumanReviewCandidate,
            HumanReviewCandidate.sample_id == HumanReviewSample.sample_id,
        )
        .join(
            HumanReviewPresentation,
            HumanReviewPresentation.presentation_id
            == HumanReviewCandidate.presentation_id,
        )
        .join(
            HumanReviewDecision,
            sa.and_(
                HumanReviewDecision.presentation_id
                == HumanReviewPresentation.presentation_id,
                HumanReviewDecision.revision == HumanReviewPresentation.revision,
            ),
        )
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == HumanReviewSample.slot_id,
        )
        .where(
            key.in_(list(keys)),
            # A decision saved before versions were recorded showed every version.
            sa.or_(
                sa.func.cardinality(shown) == 0,
                RunGroupAttemptSlot.task_id == sa.any_(shown),
            ),
        )
    )


async def _tallies(
    session: AsyncSession, key: Any, keys: Collection[UUID]
) -> dict[UUID, Tally]:
    """Each key's `Tally`, one per decision even when a run shows several outputs in
    it; a skip judges nothing, so it is only in `saved`."""
    if not keys:
        return {}
    decisions = _saved_decisions(key, keys).subquery()
    presentation = decisions.c.presentation_id
    rows = await session.execute(
        sa.select(
            decisions.c.key,
            sa.func.count(sa.distinct(presentation)).filter(decisions.c.chosen),
            sa.func.count(sa.distinct(presentation)).filter(
                decisions.c.outcome != "skip"
            ),
            sa.func.count(sa.distinct(presentation)),
        ).group_by(decisions.c.key)
    )
    return {row[0]: Tally(row[1], row[2], row[3]) for row in rows}


class Tally(NamedTuple):
    """One key's saved decisions: those choosing it, those judging (skips aside), and
    every one saved."""

    preferred: int
    decided: int
    saved: int


_NONE_SAVED = Tally(0, 0, 0)


async def _reviews(
    session: AsyncSession, key: Any, keys: Collection[UUID]
) -> list[set[UUID]]:
    """Every key a task review shows, one set per review holding one of *keys*: a
    review is one task's rounds in one benchmark or owner scope, all versions in it."""
    if not keys:
        return []
    review = (
        HumanReviewCollection.scope_key,
        HumanReviewCollection.task_org,
        HumanReviewCollection.task_name,
    )
    in_round = HumanReviewCollection.collection_id == HumanReviewSample.collection_id
    held = (
        sa.select(*review).join(HumanReviewSample, in_round).where(key.in_(list(keys)))
    )
    rows = await session.execute(
        sa.select(key, *review)
        .distinct()
        .select_from(HumanReviewSample)
        .join(HumanReviewCollection, in_round)
        .where(sa.tuple_(*review).in_(held))
    )
    shown: dict[tuple[str, str, str], set[UUID]] = {}
    for member, *scope in rows:
        shown.setdefault((scope[0], scope[1], scope[2]), set()).add(member)
    return list(shown.values())


def _leaders(reviews: list[set[UUID]], counts: dict[UUID, Tally]) -> set[UUID]:
    """The keys holding the most chosen votes in their review; tied leaders all lead,
    and a review no decision has chosen from yet has no leader."""
    # Review note: a job's tally is one review's, since a job runs one task
    # (`job_submissions.task_id`) and its group membership records only that task;
    # production held no job spanning two reviews on 2026-11-03 (0 of 6,696).
    leading: set[UUID] = set()
    for members in reviews:
        votes = {
            member: counts.get(member, _NONE_SAVED).preferred for member in members
        }
        top = max(votes.values(), default=0)
        if top > 0:
            leading.update(member for member, count in votes.items() if count == top)
    return leading


async def _standings(
    session: AsyncSession, key: Any, keys: Collection[UUID]
) -> tuple[dict[UUID, Tally], set[UUID]]:
    """The tallies of *keys* and of every key they compete with in their reviews, and
    the keys leading those reviews, in two queries."""
    reviews = await _reviews(session, key, keys)
    # Review note: standings count every output the reviewers compared, as
    # `preferred_count` does; leaving out runs a reader cannot open would mark a losing
    # run as leading. No hidden run is named: `leaders` lists only runs a reader opens.
    counts = await _tallies(session, key, set(keys).union(*reviews))
    return counts, _leaders(reviews, counts)


def _preference(
    launch: Launch, counts: Tally, leading: bool = False
) -> HumanPreferenceRead:
    """The read a list row carries; a run no round can take still shows the decisions
    it got before it closed (a purge after review), and awaits none otherwise."""
    return HumanPreferenceRead(
        machine_result_role=launch.role,
        review_enabled=launch.reviewed and (launch.open or counts.saved > 0),
        preferred_count=counts.preferred,
        decided_count=counts.decided,
        leading=leading,
    )


async def run_preferences(
    session: AsyncSession, principal: Principal | None, job_ids: Collection[UUID]
) -> dict[UUID, HumanPreferenceRead]:
    """One page of runs' declared role, saved preference counts and lead, in five
    queries; a run no run group launched, and no regrade of one, has no entry."""
    graded = await graded_runs(session, principal, Trial.job_id, job_ids)
    return await launch_preferences(
        session, {job_id: graded.get(job_id, (None, job_id))[1] for job_id in job_ids}
    )


async def launch_preferences(
    session: AsyncSession, run_of: Mapping[UUID, UUID | None]
) -> dict[UUID, HumanPreferenceRead]:
    """Each key's read from the run it is read as: that run's declared role, saved
    counts and lead; a key whose run no run group launched has no entry."""
    roles = await machine_result_roles(
        session, {run for run in run_of.values() if run is not None}
    )
    counts, leading = await _standings(session, HumanReviewSample.job_id, roles)
    return {
        job_id: _preference(
            roles[run], counts.get(run, _NONE_SAVED), leading=run in leading
        )
        for job_id, run in run_of.items()
        if run in roles
    }


async def trial_preferences(
    session: AsyncSession,
    principal: Principal | None,
    trials: Collection[tuple[UUID, UUID | None]],
) -> dict[UUID, HumanPreferenceRead]:
    """The same read for `(trial_id, job_id)` pairs, counted per trial."""
    graded = await graded_runs(
        session, principal, Trial.trial_id, {t for t, _ in trials}
    )
    preferences, _ = await _run_trial_preferences(
        session,
        {trial_id: graded.get(trial_id, (trial_id, job)) for trial_id, job in trials},
    )
    return preferences


async def _run_trial_preferences(
    session: AsyncSession, run_of: dict[UUID, tuple[UUID, UUID | None]]
) -> tuple[dict[UUID, HumanPreferenceRead], dict[UUID, Tally]]:
    """Each trial's read from the `(run trial, run job)` it was resolved to, and the
    tallies of the runs leading those runs' reviews."""
    roles = await machine_result_roles(
        session, {job for _, job in run_of.values() if job is not None}
    )
    # Review note: a trial takes its job's launch state. Production jobs hold one slot
    # (24 of 24, 2026-11-03); only a local Docker job holds several, and telling which
    # slot a trial filled needs each trial's Harbor payload, so that lane is not split.
    launched = {
        trial_id: (run, roles[job])
        for trial_id, (run, job) in run_of.items()
        if job in roles
    }
    counts, leading = await _standings(
        session, HumanReviewSample.trial_id, {run for run, _ in launched.values()}
    )
    preferences = {
        trial_id: _preference(
            launch, counts.get(run, _NONE_SAVED), leading=run in leading
        )
        for trial_id, (run, launch) in launched.items()
    }
    return preferences, {run: counts[run] for run in leading}


async def trial_preference(
    session: AsyncSession,
    principal: Principal | None,
    trial_id: UUID,
    job_id: UUID | None,
) -> HumanPreferenceRead | None:
    """One trial's read, for its detail."""
    return (await trial_preferences(session, principal, [(trial_id, job_id)])).get(
        trial_id
    )


def _openable_job(viewer: QueryViewer) -> sa.Select[Any]:
    """The one bound job, when the viewer may open its detail."""
    return sa.select(JobSubmission.job_id).where(
        JobSubmission.job_id == sa.any_(bound_ids("job_ids")),
        job_readable_to(viewer, bound_rows("job_ids"), board=True),
    )


async def trial_review(
    session: AsyncSession, principal: Principal, trial_id: UUID, job_id: UUID | None
) -> TrialHumanReviewRead:
    """One trial's saved decisions and counts, and the run its review opens from; a
    regrade reads, and opens, the run it grades. The caller has authorized the trial."""
    graded = await graded_runs(session, principal, Trial.trial_id, [trial_id])
    run_trial, run_job = graded.get(trial_id, (trial_id, job_id))
    preferences, leaders = await _run_trial_preferences(
        session, {trial_id: (run_trial, run_job)}
    )
    preference = preferences.get(trial_id)
    readable_job = (
        await session.scalar(
            viewer_statement(_openable_job, BoundViewer(is_admin=principal.is_admin)),
            {"viewer_id": principal.user_id, "job_ids": [run_job]},
        )
        if run_job is not None and preference is not None and preference.review_enabled
        else None
    )
    runs = await _readable_runs(session, principal, leaders)
    return TrialHumanReviewRead(
        trial_id=trial_id,
        job_id=run_job,
        readable_job_id=readable_job,
        human_preference=preference,
        decisions=await _decisions(session, principal, run_trial),
        leaders=[
            HumanReviewLeaderRead(
                **runs[run].model_dump(),
                preferred_count=counts.preferred,
                decided_count=counts.decided,
            )
            for run, counts in sorted(leaders.items(), key=lambda item: str(item[0]))
            if run in runs
        ],
    )


async def _readable_runs(
    session: AsyncSession, principal: Principal, trial_ids: Collection[UUID]
) -> dict[UUID, HumanReviewRunRead]:
    """The runs among *trial_ids* the reader can open, named by harness and model."""
    if not trial_ids:
        return {}
    rows = await session.execute(
        sa.select(
            Trial.trial_id, Trial.agent_name, Trial.agent_version, Trial.model_name
        ).where(Trial.trial_id.in_(list(trial_ids)), trial_visible_to(principal))
    )
    return {
        trial: HumanReviewRunRead(
            trial_id=trial, agent=agent, agent_version=version, model=model
        )
        for trial, agent, version, model in rows
    }


async def _decisions(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> list[TrialHumanReviewDecisionRead]:
    """Every reviewer's current decision on each round that shows *trial_id*'s output,
    newest round first, with the runs each chose that the reader can open."""
    decisions = (
        _saved_decisions(HumanReviewSample.trial_id, [trial_id])
        .add_columns(
            HumanReviewPresentation.reviewer_id,
            HumanReviewCollection.round_number,
            HumanReviewCandidate.label,
            HumanReviewDecision.created_at,
            HumanReviewDecision.selected_candidate_ids,
        )
        .join(
            HumanReviewCollection,
            HumanReviewCollection.collection_id == HumanReviewSample.collection_id,
        )
    )
    # Review note: uncapped on purpose; this repo adds a limit only for a measured
    # problem, and production holds one saved decision (2026-11-03). Each row is one
    # reviewer's current decision per round: reviewers times rounds, never per save.
    rows = (
        await session.execute(
            decisions.order_by(
                HumanReviewCollection.round_number.desc(),
                HumanReviewDecision.created_at.desc(),
            )
        )
    ).all()
    selected = {c for row in rows for c in row.selected_candidate_ids}
    trial_of: dict[UUID, UUID] = {}
    if selected:
        shown = await session.execute(
            sa.select(HumanReviewCandidate.candidate_id, HumanReviewSample.trial_id)
            .join(
                HumanReviewSample,
                HumanReviewSample.sample_id == HumanReviewCandidate.sample_id,
            )
            .where(HumanReviewCandidate.candidate_id.in_(list(selected)))
        )
        trial_of = {candidate: trial for candidate, trial in shown}
    runs = await _readable_runs(session, principal, set(trial_of.values()))
    return [
        TrialHumanReviewDecisionRead(
            reviewer_id=row.reviewer_id,
            round_number=row.round_number,
            label=row.label,
            outcome=row.outcome,
            chosen=row.chosen,
            saved_at=row.created_at,
            chosen_runs=[
                runs[trial_of[candidate]]
                for candidate in row.selected_candidate_ids
                if trial_of.get(candidate) in runs
            ],
        )
        for row in rows
    ]
