"""Each trial's stored keys: an account reads a trial's documents through Zero when
`users.permissions` holds one, the rule `trial_readable_to` answers per request."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobSubmission, RunListKey, RunListRow, Trial, TrialKey
from ge_api.services.run_visibility import EVIDENCE_KEY, SHARE_KEYS, run_audience_keys
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.services.visibility import job_evidence_allowed, public_task_trial_clause


def _named(job_id: Any, job_ids: Collection[UUID] | None) -> sa.ColumnElement[bool]:
    """Whether *job_id* is one of *job_ids* or no job at all; every job when None."""
    if job_ids is None:
        return sa.true()
    # A trial whose job was deleted is asked for by no job, so each pass rewrites it.
    return sa.or_(job_id == sa.any_(uuid_array(job_ids)), job_id.is_(None))


def _run_keys(
    job_ids: Collection[UUID] | None, unlisted: Collection[UUID]
) -> sa.Subquery:
    """Each job's run keys: a stored run's from `run_list_keys`, and from the rule for
    the *unlisted* jobs, which have no stored row, or for every job when None."""
    held = run_audience_keys()
    ruled = sa.select(held.c.job_id, held.c.key)
    if job_ids is None:
        return ruled.subquery("run_keys")
    # The pass stored these from the same rule (`calculate_runs`), which costs 235 ms a
    # job and 2.2 s for 500 on production (2026-11-29), so it is not run a second time.
    stored = sa.select(RunListKey.job_id, RunListKey.key).where(
        RunListKey.job_id == sa.any_(uuid_array(job_ids))
    )
    if not unlisted:
        return stored.subquery("run_keys")
    asked = held.c.job_id == sa.any_(uuid_array(unlisted))
    return sa.union_all(stored, ruled.where(asked)).subquery("run_keys")


def trial_keys(
    job_ids: Collection[UUID] | None = None, unlisted: Collection[UUID] = ()
) -> sa.CompoundSelect[Any]:
    """The keys of each trial of *job_ids* and of each trial with no job, every trial
    when None, one row each: the accounts `trial_readable_to` admits hold one."""
    run_keys = _run_keys(job_ids, unlisted)
    graded = aliased(Trial, name="graded")
    # A trial with no job has no private run to keep it from anyone.
    open_job = sa.func.coalesce(job_evidence_allowed(None), True)
    shown = Trial.owner_only.is_(False)

    def keyed(key: Any, *clauses: sa.ColumnExpressionArgument[bool]) -> sa.Select[Any]:
        """Each named trial meeting *clauses*, with *key*."""
        return (
            sa.select(Trial.trial_id, key.label("key"))
            .outerjoin(JobSubmission, JobSubmission.job_id == Trial.job_id)
            .where(_named(Trial.job_id, job_ids), *clauses)
        )

    def owned_by(user: Any) -> tuple[sa.ColumnElement[bool], ...]:
        """*user* is known and passes `trial_evidence_allowed` for the trial."""
        return (
            user.is_not(None),
            sa.or_(shown, Trial.submitted_by == user),
            sa.or_(open_job, JobSubmission.submitted_by == user),
        )

    share = sa.or_(*(run_keys.c.key.startswith(p, autoescape=True) for p in SHARE_KEYS))
    # No write asks for a trial with no job, so it holds only its submitter's key, which
    # no write narrows; operators and the public-task audience read it through REST.
    of_a_job = Trial.job_id.is_not(None)
    return sa.union(
        keyed(sa.literal(EVIDENCE_KEY), shown, open_job, of_a_job),
        keyed(sa.literal(SIGNED_IN_KEY), public_task_trial_clause(), of_a_job),
        keyed(sa.literal("user:") + Trial.submitted_by, *owned_by(Trial.submitted_by)),
        # `shared_job` and `organization_run`: the keys of the benchmarks and the
        # organization that open its run, unless private (`run_audience_keys`).
        keyed(run_keys.c.key, shown, share).join(
            run_keys, run_keys.c.job_id == Trial.job_id
        ),
        # `grades_own_run`: an added grading is read by the owner of the run it grades.
        keyed(
            sa.literal("user:") + graded.submitted_by,
            JobSubmission.adds_grade,
            *owned_by(graded.submitted_by),
        ).join(graded, graded.trial_id == JobSubmission.retry_of_trial_id),
    )


async def store_trial_keys(
    session: AsyncSession, job_ids: Collection[UUID] | None = None
) -> set[UUID]:
    """Make the stored keys of the trials of *job_ids*, every trial when None, the
    calculated ones, under the pass's lock; returns the trials whose keys changed."""
    if job_ids is not None and not job_ids:
        return set()
    unlisted: set[UUID] = set()
    named: sa.ColumnElement[bool] = sa.true()
    if job_ids is not None:
        asked = sa.any_(uuid_array(job_ids))
        listed = sa.select(RunListRow.job_id).where(RunListRow.job_id == asked)
        unlisted = set(job_ids) - set(await session.scalars(listed))
        named = TrialKey.trial_id.in_(
            sa.select(Trial.trial_id).where(_named(Trial.job_id, job_ids))
        )
    want = trial_keys(job_ids, unlisted).cte("want")
    wanted = sa.exists().where(
        want.c.trial_id == TrialKey.trial_id, want.c.key == TrialKey.key
    )
    # One statement, so the keys are calculated once: it deletes the rows no longer
    # wanted and inserts the missing ones, and a row that stays is not written.
    gone = (
        sa.delete(TrialKey)
        .where(named, ~wanted)
        .returning(TrialKey.trial_id)
        .cte("gone")
    )
    added = (
        insert(TrialKey)
        .from_select(["trial_id", "key"], sa.select(want.c.trial_id, want.c.key))
        .on_conflict_do_nothing()
        .returning(TrialKey.trial_id)
        .cte("added")
    )
    moved = sa.union(sa.select(gone.c.trial_id), sa.select(added.c.trial_id))
    return set(await session.scalars(moved))


async def drop_trial_keys(session: AsyncSession, job_ids: Collection[UUID]) -> None:
    """Drop the stored keys of the trials of *job_ids*, and each key but its submitter's
    of every trial no job holds, until a pass stores the keys again."""
    # A trial that left one of these jobs names none and may hold that run's share keys;
    # its submitter's key is the rule's for any trial with no job, so that row stays.
    own = sa.literal("user:") + Trial.submitted_by
    dropped = sa.exists().where(
        Trial.trial_id == TrialKey.trial_id,
        _named(Trial.job_id, job_ids),
        sa.or_(Trial.job_id.is_not(None), TrialKey.key.is_distinct_from(own)),
    )
    await session.execute(sa.delete(TrialKey).where(dropped))
