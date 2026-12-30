"""Batched observations using shared trial visibility and reward rules."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CompletedRound,
    Job,
    JobEnv,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialOutcome,
    TrialReward,
)
from ge_api.db.tables.authoring import DraftRevisionRun
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.schemas import (
    JudgeSelectorsRead,
    RunGroupAttemptExecutionRead,
    TrialCriterionResultRead,
    TrialDetail,
    TrialRewardRead,
)
from ge_api.services.board_inputs import class_of_failure
from ge_api.services.dataset_leaderboard import stored_sample_order
from ge_api.services.jobs import judge_selectors_for_jobs
from ge_api.services.regrade import resolve_regrade_roots
from ge_api.services.reward_rules import (
    display_reward,
    display_solved,
    reward_agent,
    reward_rows,
    row_of,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_group_retries import list_run_group_attempt_execution_history
from ge_api.services.run_group_visibility import (
    BoundViewer,
    bind_viewer,
    bound_ids,
    viewer_statement,
)
from ge_api.services.run_groups import RunGroupNotFound, read_run_group
from ge_api.services.run_visibility import job_visible_to
from ge_api.services.runs import viewer_owns
from ge_api.services.task_access import QueryViewer
from ge_api.services.trace_metrics import (
    MAX_TRACE_PROJECTION_BYTES,
    current_projection,
    objects,
    source_revision,
)
from ge_api.services.trial_artifacts import trial_traces_visible_to
from ge_api.services.trial_policy import agent_worked
from ge_api.services.trial_projection import leaderboard_counted_trial_ids, trial_read
from ge_api.services.visibility import (
    trial_plainly_visible_to,
    trial_visible_to,
    trial_visible_to_candidates,
    visible_to,
)
from ge_cli_core.harbor.seat_scores import team_rewards
from ge_core.metering.payer import failure_class
from ge_core.models.load_settings import published_load_settings
from ge_core.ports.identity import Principal
from ge_core.retry_policy import failure_kind
from ge_core.reward_map import RewardMapRow

MAX_SNAPSHOT_ENTRIES = 50_000
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024

type SnapshotTarget = UUID | frozenset[UUID]


def _reject_oversized_snapshot() -> None:
    """Reject an entire selection rather than silently truncating comparisons."""
    raise HTTPException(413, "Comparison exceeds the snapshot size limit")


def trial_set(trial_ids: Sequence[UUID]) -> frozenset[UUID]:
    """The posted ids as a set; the entry limit counts the list, repeats included."""
    if len(trial_ids) > MAX_SNAPSHOT_ENTRIES:
        _reject_oversized_snapshot()
    return frozenset(trial_ids)


def _graded_by(trials: sa.ColumnElement[bool]) -> sa.CompoundSelect[Any]:
    """The *trials* and, for a replacing regrade among them, the root it stands for:
    `retry_grading_job` points every later grading at that root."""
    return sa.union(
        sa.select(Trial.trial_id).where(trials),
        sa.select(JobSubmission.retry_of_trial_id).where(
            JobSubmission.job_id.in_(sa.select(Trial.job_id).where(trials)),
            JobSubmission.replaces_grade,
            JobSubmission.retry_of_trial_id.is_not(None),
        ),
    )


def _gradings_of(trials: sa.ColumnElement[bool]) -> sa.Select[Any]:
    """The additional-grading jobs of *trials*: another judge's grade of those runs."""
    return sa.select(JobSubmission.job_id).where(
        JobSubmission.retry_of_trial_id.in_(_graded_by(trials)),
        JobSubmission.adds_grade,
    )


def _with_additional_gradings(
    job_ids: sa.Select[Any] | sa.CompoundSelect[Any],
) -> sa.CompoundSelect[Any]:
    """*job_ids* and the additional gradings of their trials: another judge's grade
    of a group's run belongs to the group's analysis, beside the counted one."""
    return sa.union(job_ids, _gradings_of(Trial.job_id.in_(job_ids)))


def _with_member_gradings(
    members: sa.ColumnElement[bool],
) -> tuple[sa.CompoundSelect[Any], sa.ColumnElement[bool]]:
    """Members' jobs plus their additional gradings, and the members with those
    gradings' trials: never a member's sibling trials, which the set did not ask for."""
    added = _gradings_of(members)
    job_ids = sa.union(sa.select(Trial.job_id).where(members), added)
    return job_ids, sa.or_(members, Trial.job_id.in_(added))


async def _added_gradings(
    session: AsyncSession, principal: Principal, trials: Sequence[Trial]
) -> set[UUID]:
    """Added gradings of these trials in any state, trial or none (queued, or failed
    before Harbor wrote one), shown as the trial page's gradings list shows them."""
    if not trials:
        return set()
    graded = sa.orm.aliased(Trial)
    return set(
        await session.scalars(
            sa.select(JobSubmission.job_id)
            .join(graded, graded.trial_id == JobSubmission.retry_of_trial_id)
            .where(
                graded.trial_id.in_(
                    _graded_by(Trial.trial_id.in_([t.trial_id for t in trials]))
                ),
                JobSubmission.adds_grade,
                JobSubmission.purged_at.is_(None),
                sa.or_(
                    job_visible_to(principal), graded.submitted_by == principal.user_id
                ),
            )
        )
    )


type SnapshotSources = tuple[
    list[tuple[Any, Any]],
    sa.Select[Any] | sa.CompoundSelect[Any],
    sa.Select[Any] | sa.CompoundSelect[Any],
    sa.ColumnElement[bool],
]


async def _run_group_snapshot_sources(
    session: AsyncSession, principal: Principal, target_id: UUID
) -> SnapshotSources:
    """Authorize the group owner before describing its retained source rows."""
    sources: list[tuple[Any, Any]] = []
    try:
        await read_run_group(session, target_id, principal)
    except RunGroupNotFound as exc:
        raise HTTPException(404, "Run unavailable") from exc
    sources.extend(
        (table, table.group_id == target_id)
        for table in (
            RunGroup,
            RunGroupTarget,
            RunGroupTask,
            RunGroupJob,
            RunGroupAttemptSlot,
            RunGroupAttemptExecution,
        )
    )
    job_ids = _with_additional_gradings(
        sa.select(group_job_membership(group_ids=[target_id]).c.job_id)
    )
    trial_condition = Trial.job_id.in_(job_ids)
    task_ids: sa.CompoundSelect[Any] = sa.union(
        sa.select(RunGroupTask.task_id).where(RunGroupTask.group_id == target_id),
        sa.select(Trial.task_id).where(trial_condition),
    )
    return sources, job_ids, task_ids, trial_condition


async def _member_snapshot_sources(
    session: AsyncSession,
    principal: Principal,
    members: frozenset[UUID] | sa.Subquery,
    missing: str,
) -> SnapshotSources:
    """Authorize every listed trial without materializing their stored payloads; the
    sources take the members' added gradings too, for a round and a trial set alike."""
    if await _any_inaccessible(session, principal, members):
        raise HTTPException(404, missing)
    if isinstance(members, frozenset):
        members = _trial_set_members(members)
    job_ids, trial_condition = _with_member_gradings(
        Trial.trial_id.in_(sa.select(members.c.trial_id))
    )
    task_ids = sa.select(Trial.task_id).where(trial_condition)
    return [], job_ids, task_ids, trial_condition


async def _round_snapshot_sources(
    session: AsyncSession, principal: Principal, target_id: UUID
) -> SnapshotSources:
    """Authorize all round members as one trial set beside the round row."""
    exists = await session.scalar(
        sa.select(CompletedRound.round_id).where(CompletedRound.round_id == target_id)
    )
    if exists is None:
        raise HTTPException(404, "Round unavailable")
    members = (
        sa.select(sa.func.unnest(CompletedRound.member_trial_ids).label("trial_id"))
        .where(CompletedRound.round_id == target_id)
        .subquery()
    )
    sources, job_ids, task_ids, trial_condition = await _member_snapshot_sources(
        session, principal, members, "Round unavailable"
    )
    sources.append((CompletedRound, CompletedRound.round_id == target_id))
    return sources, job_ids, task_ids, trial_condition


def _unplain_members(viewer: QueryViewer, members: sa.Subquery) -> sa.Select[Any]:
    """The listed trials the plain rule does not admit."""
    return sa.select(members.c.trial_id).where(
        ~sa.exists().where(
            Trial.trial_id == members.c.trial_id, trial_plainly_visible_to(viewer)
        )
    )


def _unplain_trials(viewer: QueryViewer) -> sa.Select[Any]:
    """`_unplain_members` of the trial ids each call binds."""
    return _unplain_members(viewer, _listed(bound_ids("trial_ids")))


def _hidden_trials(viewer: QueryViewer, any_one: bool) -> sa.Select[Any]:
    """The bound trials invisible to the viewer, or whether there is *any_one*; the
    shared-run lineage starts from those trials' jobs."""
    ids = bound_ids("trial_ids")
    rest = _listed(ids)
    cand_trial = aliased(Trial, name="candidate_trial")
    candidates = (
        sa.select(cand_trial.job_id)
        .where(cand_trial.trial_id == sa.any_(ids), cand_trial.job_id.is_not(None))
        .distinct()
    )
    invisible = ~sa.exists().where(
        Trial.trial_id == rest.c.trial_id,
        trial_visible_to_candidates(viewer, candidates),
    )
    if any_one:
        return sa.select(sa.exists().where(invisible).select_from(rest))
    return sa.select(rest.c.trial_id).where(invisible)


async def _left_to_lineage(
    session: AsyncSession, principal: Principal, members: frozenset[UUID] | sa.Subquery
) -> tuple[BoundViewer, dict[str, Any]] | None:
    """What `_hidden_trials` binds to judge the listed trials the plain rule does not
    admit; None when it admits them all."""
    # Two statements, since one plans the shared-run lineage even when no member needs
    # it (APEX, 1,802 public trials: 0.7 s a check for a contributor, 2026-10-28).
    viewer, bindings = bind_viewer(principal)
    if isinstance(members, frozenset):
        unplain = await session.scalars(
            viewer_statement(_unplain_trials, viewer),
            {**bindings, "trial_ids": sorted(members)},
        )
    else:
        # A round's own row lists its members, so there are no ids to bind.
        unplain = await session.scalars(_unplain_members(principal, members))
    pending = sorted(set(unplain))
    if not pending:
        return None
    return viewer, {**bindings, "trial_ids": pending}


async def _any_inaccessible(
    session: AsyncSession, principal: Principal, members: frozenset[UUID] | sa.Subquery
) -> bool:
    """Whether one listed trial is invisible to the principal."""
    left = await _left_to_lineage(session, principal, members)
    if left is None:
        return False
    viewer, bindings = left
    return bool(
        await session.scalar(viewer_statement(_hidden_trials, viewer, True), bindings)
    )


def _listed(ids: sa.BindParameter[list[UUID]]) -> sa.Subquery:
    """One id array as rows named `trial_id`."""
    return sa.select(sa.func.unnest(ids).label("trial_id")).subquery()


def _trial_set_members(trial_ids: frozenset[UUID]) -> sa.Subquery:
    """List requested trial ids as rows so the round authorization applies to them."""
    return _listed(uuid_array(sorted(trial_ids)))


async def authorize_trial_set(
    session: AsyncSession, principal: Principal, trial_ids: frozenset[UUID]
) -> None:
    """Refuse the whole set when any one trial is invisible to the principal."""
    await _member_snapshot_sources(session, principal, trial_ids, "Trials unavailable")


async def trial_set_readable(
    session: AsyncSession, principal: Principal, trial_ids: frozenset[UUID]
) -> bool:
    """Whether the principal reads every trial: `authorize_trial_set`'s rule."""
    return not await _any_inaccessible(session, principal, trial_ids)


async def readable_trial_sets(
    session: AsyncSession,
    principal: Principal,
    sets: Mapping[UUID, Collection[UUID]],
) -> set[UUID]:
    """The keys of *sets* `trial_set_readable` admits, all asked in its two statements;
    the ids of unreadable trials stay here."""
    listed: frozenset[UUID] = frozenset().union(*sets.values())
    left = await _left_to_lineage(session, principal, listed)
    if left is None:
        return set(sets)
    viewer, bindings = left
    hidden = set(
        await session.scalars(viewer_statement(_hidden_trials, viewer, False), bindings)
    )
    return {key for key, trial_ids in sets.items() if hidden.isdisjoint(trial_ids)}


async def _admit_snapshot(
    session: AsyncSession, principal: Principal, kind: str, target: SnapshotTarget
) -> None:
    """Measure authorized source rows in SQL before loading their bodies."""
    if isinstance(target, frozenset):
        if len(target) > MAX_SNAPSHOT_ENTRIES:
            _reject_oversized_snapshot()
        sources, job_ids, task_ids, trial_condition = await _member_snapshot_sources(
            session, principal, target, "Trials unavailable"
        )
    else:
        resolve = (
            _run_group_snapshot_sources
            if kind == "run_group"
            else _round_snapshot_sources
        )
        sources, job_ids, task_ids, trial_condition = await resolve(
            session, principal, target
        )
    trial_ids = sa.select(Trial.trial_id).where(trial_condition)
    sources.extend(
        [
            (Trial, trial_condition),
            (JobSubmission, JobSubmission.job_id.in_(job_ids)),
            (Job, Job.job_id.in_(job_ids)),
            (JobEnv, JobEnv.job_id.in_(job_ids)),
            (JobGatewayRoute, JobGatewayRoute.job_id.in_(job_ids)),
            (DraftRevisionRun, DraftRevisionRun.job_id.in_(job_ids)),
            (Task, Task.task_id.in_(task_ids)),
            (TrialReward, TrialReward.trial_id.in_(trial_ids)),
            (TrialCriterionResult, TrialCriterionResult.trial_id.in_(trial_ids)),
            (TrialMetricProjection, TrialMetricProjection.trial_id.in_(trial_ids)),
        ]
    )
    await admit_rows(session, sources)


async def admit_rows(session: AsyncSession, sources: list[tuple[Any, Any]]) -> None:
    """Refuse a read whose source rows exceed the snapshot entry or byte limit."""
    sizes = []
    for model, condition in sources:
        row_bytes = sa.func.octet_length(
            sa.cast(sa.func.row_to_json(model.__table__.table_valued()), sa.Text)
        )
        sizes.append(
            sa.select(
                sa.func.count().label("entries"),
                sa.func.coalesce(sa.func.sum(row_bytes), 0).label("encoded_bytes"),
            )
            .select_from(model)
            .where(condition)
        )
    totals = sa.union_all(*sizes).subquery()
    entries, encoded_bytes = (
        await session.execute(
            sa.select(
                sa.func.sum(totals.c.entries), sa.func.sum(totals.c.encoded_bytes)
            )
        )
    ).one()
    if entries > MAX_SNAPSHOT_ENTRIES or encoded_bytes > MAX_SNAPSHOT_BYTES:
        _reject_oversized_snapshot()


async def _resolve_target(
    session: AsyncSession, principal: Principal, kind: str, target: SnapshotTarget
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[Trial]]:
    """Resolve visible run members and reject partially visible trial sets."""
    group = None
    lineage: list[dict[str, Any]] = []
    member_ids: set[UUID] = set()
    missing = "Round unavailable"
    if isinstance(target, frozenset):
        member_ids = set(target)
        missing = "Trials unavailable"
        _, condition = _with_member_gradings(Trial.trial_id.in_(member_ids))
    elif kind == "run_group":
        try:
            group = await read_run_group(session, target, principal)
            cursor = None
            while True:
                rows, _, cursor = await list_run_group_attempt_execution_history(
                    session, target, principal, limit=200, cursor=cursor
                )
                lineage.extend(
                    RunGroupAttemptExecutionRead.model_validate(
                        row, from_attributes=True
                    ).model_dump(mode="json")
                    for row in rows
                )
                if len(lineage) > MAX_SNAPSHOT_ENTRIES:
                    _reject_oversized_snapshot()
                if cursor is None:
                    break
        except RunGroupNotFound as exc:
            raise HTTPException(404, "Run unavailable") from exc
        condition = Trial.job_id.in_(
            _with_additional_gradings(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id.in_({UUID(row["job_id"]) for row in lineage})
                )
            )
        )
    else:
        round_row = await session.get(CompletedRound, target)
        if round_row is None:
            raise HTTPException(404, "Round unavailable")
        member_ids = set(round_row.member_trial_ids)
        _, condition = _with_member_gradings(Trial.trial_id.in_(member_ids))
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(condition, trial_visible_to(principal))
            .order_by(Trial.started_at, Trial.trial_id)
            .limit(MAX_SNAPSHOT_ENTRIES + 1)
        )
    )
    if len(trials) > MAX_SNAPSHOT_ENTRIES:
        _reject_oversized_snapshot()
    # Every member must be visible; a member set's added gradings ride beside them.
    if kind != "run_group" and len({t.trial_id for t in trials} & member_ids) != len(
        member_ids
    ):
        raise HTTPException(404, missing)
    return group.model_dump(mode="json") if group else None, lineage, trials


def _project_trial(
    trial: Trial,
    rule: RewardMapRow,
    principal: Principal,
    job: JobSubmission | None,
    rewards: list[TrialRewardRead],
    criteria: list[TrialCriterionResultRead],
    judge: JudgeSelectorsRead | None,
    job_trial_count: int,
    scored: bool,
) -> dict[str, Any]:
    """Project chart fields with the same reward and payload visibility rules."""
    detail = TrialDetail.model_validate(trial_read(trial, principal, scored=scored))
    detail.rewards = rewards
    detail.criterion_results = criteria
    agent = reward_agent(trial)
    worked = agent_worked(trial.harbor_payload, trial.n_output_tokens)
    detail.reward_dimension, detail.reward = display_reward(
        ((r.dimension, r.value) for r in detail.rewards),
        rule,
        agent_name=agent,
        worked=worked,
    )
    detail.solved = display_solved(
        ((r.dimension, r.value) for r in detail.rewards),
        rule,
        worked=worked,
        agent_name=agent,
    )
    # Review finding (the board calls more trials failed than `attempt_outcome` does)
    # does not hold: `failed_attempt` in `trial_policy.py` tests the same payload key,
    # and an exception or errored grade without it is stored as `void`, with no class.
    detail.failure_class = class_of_failure(  # type: ignore[assignment]
        detail.attempt_outcome or "",
        job.failure_reason if job else None,
        trial.harbor_payload,
        trial.n_output_tokens,
        regrade=job is not None and job.retry_of_trial_id is not None,
    )
    detail.judge = judge
    # Unlike trial detail, this snapshot keeps only chart timing and step fields.
    if not detail.redacted and (job is None or job.purged_at is None):
        payload = trial.harbor_payload or {}
        detail.harbor_payload = {
            key: payload[key]
            for key in (
                "agent_execution",
                "agent_setup",
                "environment_setup",
                "verifier",
                "_ge_gateway_usage",
            )
            if key in payload
        }
        usage = detail.harbor_payload.get("_ge_gateway_usage")
        # A round subset cannot attribute a multi-trial job's copied totals.
        if (
            isinstance(usage, dict)
            and usage.get("scope") == "job"
            and job_trial_count != 1
        ):
            detail.harbor_payload.pop("_ge_gateway_usage")
        detail.harbor_payload["step_results"] = [
            {
                key: _team_grade(step[key]) if key == "verifier_result" else step[key]
                for key in (
                    "step_name",
                    "agent_execution",
                    "agent_skipped",
                    "verifier",
                    "agent_result",
                    "verifier_result",
                    "exception_info",
                )
                if key in step
            }
            for step in objects(payload.get("step_results"))
        ]
    return detail.model_dump(mode="json")


def _team_grade(verifier: Any) -> Any:
    """A step's verifier result without the seat scores its grader declared."""
    if not isinstance(verifier, dict) or not isinstance(verifier.get("rewards"), dict):
        return verifier
    return {**verifier, "rewards": dict(team_rewards(verifier["rewards"]))}


def _text(value: UUID | None) -> str | None:
    """A UUID as JSON text, or null."""
    return str(value) if value is not None else None


async def _regraded_trials(
    session: AsyncSession, jobs: dict[UUID, JobSubmission]
) -> dict[UUID, UUID]:
    """Each regrade job's root trial: the original review it re-judged, however many
    regrades deep. A lineage the walk refuses (a cycle) is left out."""
    sources = {
        job_id: job.retry_of_trial_id
        for job_id, job in jobs.items()
        if job.retry_of_trial_id is not None
    }
    if not sources:
        return {}
    found = await session.scalars(
        sa.select(Trial).where(
            Trial.trial_id == sa.any_(uuid_array(set(sources.values())))
        )
    )
    roots = await resolve_regrade_roots(session, list(found), check_source=False)
    return {
        job_id: root.trial.trial_id
        for job_id, source_id in sources.items()
        if (root := roots.get(source_id)) is not None
        and not root.cyclic
        # A replacement that rewrote its original row in place is the slot's one record.
        and root.trial.job_id != job_id
    }


def _project_jobs(
    jobs: dict[UUID, JobSubmission],
    trials: list[Trial],
    drafts: dict[UUID, UUID],
    routes: dict[UUID, JobGatewayRoute],
    principal: Principal,
    graded: dict[UUID, UUID],
) -> dict[str, Any]:
    """Project job timing, frozen configuration with public argument fingerprints, the
    failure's kind and class, and for a regrade the trial whose review it re-judged."""
    trial_ids_by_job: dict[UUID, list[str]] = defaultdict(list)
    for trial in trials:
        if trial.job_id is not None:
            trial_ids_by_job[trial.job_id].append(str(trial.trial_id))
    job_reads = {}
    for job_id, job in jobs.items():
        route = routes.get(job_id)
        own = viewer_owns(job, principal)
        job_reads[str(job_id)] = {
            "status": str(job.status),
            "environment": job.environment,
            "trial_ids": trial_ids_by_job.get(job_id, []),
            "draft_revision_id": str(drafts[job_id]) if job_id in drafts else None,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "failure_kind": (
                str(kind) if (kind := failure_kind(job.failure_reason)) else None
            ),
            "failure_class": (
                failure_class(job.failure_reason) if job.failure_reason else None
            ),
            "retry_of_trial_id": _text(job.retry_of_trial_id),
            "source_agent_job_id": _text(job.source_agent_job_id),
            "graded_trial_of": _text(graded.get(job_id)),
            "grading_purpose": job.grading_purpose,
            **{
                field: getattr(route, field, None)
                for field in (
                    "model_quantization",
                    "judge_model_quantization",
                    "model_sampling",
                    "judge_model_sampling",
                    "model_parallel_slots",
                )
            },
            "model_load_settings": (
                route.model_load_settings
                if own
                else published_load_settings(route.model_load_settings)
            )
            if route
            else {},
        }
    return job_reads


async def _sample_order(session: AsyncSession, trials: Sequence[Trial]) -> list[str]:
    """The *trials*' ids in the order the boards number a task's repeats; one with no
    stored key is placed by its own finish."""
    stored = {
        trial_id: key
        for trial_id, *key in await session.execute(
            sa.select(TrialOutcome.trial_id, *stored_sample_order()).where(
                TrialOutcome.trial_id.in_([trial.trial_id for trial in trials])
            )
        )
    }

    def place(trial: Trial) -> list[tuple[bool, Any]]:
        """The trial's stored key with its own values in the gaps, nulls last."""
        own = (trial.finished_at, None, trial.finished_at, trial.trial_id)
        key = stored.get(trial.trial_id, own)
        filled = [a if a is not None else b for a, b in zip(key, own, strict=True)]
        return [(value is None, value) for value in filled]

    return [str(trial.trial_id) for trial in sorted(trials, key=place)]


async def _cached_projections(
    session: AsyncSession,
    principal: Principal,
    trials: list[Trial],
    jobs: dict[UUID, JobSubmission],
) -> dict[str, Any]:
    """Return compatible compact metrics only for visible, unpurged traces."""
    trial_ids = [trial.trial_id for trial in trials]
    readable = set(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.trial_id.in_(trial_ids), trial_traces_visible_to(principal)
            )
        )
    )
    by_id = {t.trial_id: t for t in trials}
    projections = {}
    for cached in await session.scalars(
        sa.select(TrialMetricProjection).where(
            TrialMetricProjection.trial_id.in_(readable),
            sa.func.octet_length(sa.cast(TrialMetricProjection.document, sa.Text))
            <= MAX_TRACE_PROJECTION_BYTES,
        )
    ):
        trial = by_id[cached.trial_id]
        job = jobs.get(trial.job_id) if trial.job_id else None
        if job and job.purged_at is None:
            projection = current_projection(
                cached, source_revision(trial, job), allow_prior=True
            )
            if projection is not None:
                projections[str(trial.trial_id)] = projection
    return projections


async def indexed_snapshot(
    session: AsyncSession, principal: Principal, kind: str, target: SnapshotTarget
) -> dict[str, Any]:
    """Batch an authorized run, round or explicit trial set without artifact I/O."""
    await _admit_snapshot(session, principal, kind, target)
    group, lineage, trials = await _resolve_target(session, principal, kind, target)
    job_ids = {t.job_id for t in trials if t.job_id} | {
        UUID(row["job_id"]) for row in lineage
    }
    job_ids |= await _added_gradings(session, principal, trials)
    jobs = {
        j.job_id: j
        for j in await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
        )
    }
    job_trial_counts = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(Trial.job_id, sa.func.count(Trial.trial_id))
            .where(Trial.job_id.in_(job_ids))
            .group_by(Trial.job_id)
        )
    }
    trial_ids = [t.trial_id for t in trials]
    rewards: dict[UUID, list[TrialRewardRead]] = defaultdict(list)
    criteria: dict[UUID, list[TrialCriterionResultRead]] = defaultdict(list)
    for row in await session.scalars(
        sa.select(TrialReward)
        .where(TrialReward.trial_id.in_(trial_ids))
        .order_by(TrialReward.dimension)
    ):
        rewards[row.trial_id].append(TrialRewardRead.model_validate(row))
    for criterion in await session.scalars(
        sa.select(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id.in_(trial_ids))
        .order_by(TrialCriterionResult.dimension, TrialCriterionResult.criterion_id)
    ):
        criteria[criterion.trial_id].append(
            TrialCriterionResultRead.model_validate(criterion)
        )
    judges = await judge_selectors_for_jobs(session, list(job_ids))
    drafts = {
        job_id: revision_id
        for job_id, revision_id in await session.execute(
            sa.select(DraftRevisionRun.job_id, DraftRevisionRun.revision_id).where(
                DraftRevisionRun.job_id.in_(job_ids)
            )
        )
    }
    routes = {
        r.job_id: r
        for r in await session.scalars(
            sa.select(JobGatewayRoute).where(JobGatewayRoute.job_id.in_(job_ids))
        )
    }
    task_ids = {t.task_id for t in trials if t.task_id} | {
        UUID(row["task_id"]) for row in lineage
    }
    tasks = {
        str(t.task_id): {"org": t.org, "name": t.name, "digest": t.digest}
        for t in await session.scalars(
            sa.select(Task).where(Task.task_id.in_(task_ids), visible_to(principal))
        )
    }
    rules = await reward_rows(session, {t.task_id for t in trials})
    scored = await leaderboard_counted_trial_ids(session, [t.trial_id for t in trials])
    details = {
        str(trial.trial_id): _project_trial(
            trial,
            row_of(rules, trial.task_id),
            principal,
            jobs.get(trial.job_id) if trial.job_id else None,
            rewards[trial.trial_id],
            criteria[trial.trial_id],
            judges.get(trial.job_id) if trial.job_id else None,
            job_trial_counts.get(trial.job_id, 0),
            trial.trial_id in scored,
        )
        for trial in trials
    }
    job_reads = _project_jobs(
        jobs, trials, drafts, routes, principal, await _regraded_trials(session, jobs)
    )
    projections = await _cached_projections(session, principal, trials, jobs)
    snapshot: dict[str, Any] = {
        "projections": projections,
        "group": group,
        "lineage": lineage,
        "jobs": job_reads,
        "trials": details,
        "tasks": tasks,
    }
    if isinstance(target, frozenset):
        # Of the trials read above, so never an id this reader may not see, and without
        # another judge's gradings, which ride beside the set.
        asked = [trial for trial in trials if trial.trial_id in target]
        snapshot["sample_order"] = await _sample_order(session, asked)
    # In one step: the piece-by-piece encoder held the event loop (2026-12-24).
    # Review findings do not hold: `_admit_snapshot` refused larger source rows before
    # any was loaded, and Postgres stores no lone surrogate for `encode` to fail on.
    encoded = json.dumps(snapshot, default=str, ensure_ascii=False).encode()
    if len(encoded) > MAX_SNAPSHOT_BYTES:
        _reject_oversized_snapshot()
    return snapshot
