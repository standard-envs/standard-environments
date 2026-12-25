"""Server-owned run readiness for authored task revisions."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    Task,
    Trial,
    TrialTeamMember,
    ValidityGateRun,
)
from ge_api.services.trial_policy import recorded_agent
from ge_cli_core.team import TEAM_HARNESS
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.team_evidence import NEVER_WORKED
from ge_core.models.review import AuthoredRunStatus
from ge_core.models.task import TaskProvenance
from ge_core.ports.runner import RunStatus

#: One run: its job's status, whether a trial of it counts, and when it ended.
_Run = tuple[RunStatus, bool, datetime]


def _by_model_or_team() -> sa.ColumnElement[bool]:
    """A trial that names its model, or a team's, whose models are on its seats."""
    return sa.or_(
        sa.func.length(sa.func.trim(Trial.model_name)) > 0,
        Trial.agent_name == TEAM_HARNESS,
    )


def _agent_ran() -> sa.Exists:
    """A trial with a seat that worked, by `_worked`'s rule on the stored columns. An
    exit has none: a recorded seat `not_started` or `not_installed` counts."""
    return sa.exists().where(
        TrialTeamMember.trial_id == Trial.trial_id,
        TrialTeamMember.lifecycle_status.not_in(sorted(NEVER_WORKED)),
        TrialTeamMember.observed_cli.is_distinct_from("script"),
        TrialTeamMember.assigned.is_distinct_from(False),
        recorded_agent(),
    )


def _ended_at() -> sa.ColumnElement[datetime]:
    """When a job ended; one with no stamp counts from its submission."""
    return sa.func.coalesce(JobSubmission.finished_at, JobSubmission.submitted_at)


def _run_status(runs: list[_Run]) -> AuthoredRunStatus:
    """One success wins, then a run still going; else the last to end says why."""
    if any(status is RunStatus.SUCCEEDED and worked for status, worked, _ in runs):
        return AuthoredRunStatus.COMPLETED
    if any(status in (RunStatus.PENDING, RunStatus.RUNNING) for status, _, _ in runs):
        return AuthoredRunStatus.RUNNING
    if not runs:
        return AuthoredRunStatus.NOT_RUN
    # Runs tied for last read cancelled only if all of them were, in any row order.
    last = max(ended for _, _, ended in runs)
    if all(status is RunStatus.CANCELLED for status, _, ended in runs if ended == last):
        return AuthoredRunStatus.CANCELLED
    return AuthoredRunStatus.FAILED


async def _revision_runs(
    session: AsyncSession,
    revisions: Sequence[tuple[UUID, str, str]],
) -> dict[UUID, list[_Run]]:
    """The runs of each (revision id, Harbor digest, contributor id), read in one
    query however many are asked."""
    if not revisions:
        return {}
    rows = (
        await session.execute(
            sa.select(
                DraftRevisionRun.revision_id,
                JobSubmission.status,
                sa.exists().where(
                    Trial.job_id == JobSubmission.job_id,
                    Trial.task_digest == DraftRevisionRun.digest,
                    Trial.finished_at.is_not(None),
                    Trial.exception_type.is_(None),
                    _by_model_or_team(),
                ),
                _ended_at(),
            )
            .join(DraftRevisionRun, DraftRevisionRun.job_id == JobSubmission.job_id)
            .where(
                in_arrays(
                    (
                        DraftRevisionRun.revision_id,
                        DraftRevisionRun.digest,
                        JobSubmission.submitted_by,
                    ),
                    uuid_array(revision_id for revision_id, _, _ in revisions),
                    text_array(digest for _, digest, _ in revisions),
                    text_array(contributor for _, _, contributor in revisions),
                ),
                JobSubmission.kind == "harbor_run",
            )
        )
    ).all()
    found: dict[UUID, list[_Run]] = {revision_id: [] for revision_id, _, _ in revisions}
    for revision_id, status, worked, ended_at in rows:
        found[revision_id].append((status, worked, ended_at))
    return found


async def authored_revision_run_statuses(
    session: AsyncSession,
    revisions: Sequence[tuple[UUID, str, str]],
) -> dict[UUID, AuthoredRunStatus]:
    """The author-run status of each (revision id, Harbor digest, contributor id),
    read in one query however many are asked."""
    found = await _revision_runs(session, revisions)
    return {revision_id: _run_status(runs) for revision_id, runs in found.items()}


async def authored_revision_run_status(
    session: AsyncSession,
    revision: DraftRevision,
    contributor_id: str,
) -> AuthoredRunStatus:
    """Read the strongest retained author-run fact for one immutable revision."""
    # Kept: review.py calls it, so it shares the list's query rather than a
    # second copy of it.
    found = await authored_revision_run_statuses(
        session, [(revision.revision_id, revision.harbor_digest, contributor_id)]
    )
    return found[revision.revision_id]


async def authored_task_run_status(
    session: AsyncSession,
    task: Task,
) -> AuthoredRunStatus:
    """Read author testing for one immutable task; source benchmarks opt out."""
    if (
        task.provenance is TaskProvenance.BENCHMARK_REFERENCE
        and task.forked_from_digest is None
        and task.source_draft_revision_id is None
    ):
        return AuthoredRunStatus.NOT_APPLICABLE
    runs: list[_Run] = []
    if task.source_draft_revision_id is not None:
        revision = await session.get(DraftRevision, task.source_draft_revision_id)
        if revision is not None and revision.harbor_digest == task.digest:
            drafted = await _revision_runs(
                session,
                [(revision.revision_id, revision.harbor_digest, task.contributor_id)],
            )
            runs += drafted[revision.revision_id]
    # A package's launcher runs a changed copy, so its trial keeps another digest.
    launched = JobSubmission.harbor_job_config.has_key(START_SH_KEY)
    rows = (
        await session.execute(
            sa.select(
                JobSubmission.status,
                sa.exists().where(
                    Trial.job_id == JobSubmission.job_id,
                    Trial.task_id == task.task_id,
                    sa.case(
                        (launched, _agent_ran()), else_=Trial.task_digest == task.digest
                    ),
                    Trial.finished_at.is_not(None),
                    Trial.exception_type.is_(None),
                    _by_model_or_team(),
                ),
                _ended_at(),
            ).where(
                JobSubmission.kind == "harbor_run",
                JobSubmission.task_id == task.task_id,
                JobSubmission.submitted_by == task.contributor_id,
                JobSubmission.retry_of_trial_id.is_(None),
                ~sa.exists().where(ValidityGateRun.job_id == JobSubmission.job_id),
                # A passed run with no agent, a preflight, says nothing of the task.
                ~sa.and_(
                    launched,
                    JobSubmission.status == RunStatus.SUCCEEDED,
                    ~sa.exists().where(
                        Trial.job_id == JobSubmission.job_id, _agent_ran()
                    ),
                ),
            )
        )
    ).all()
    runs += [(status, worked, ended_at) for status, worked, ended_at in rows]
    return _run_status(runs)
