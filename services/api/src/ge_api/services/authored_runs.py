"""Server-owned run readiness for authored task revisions."""

from __future__ import annotations

from collections.abc import Sequence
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
    ValidityGateRun,
)
from ge_core.models.review import AuthoredRunStatus
from ge_core.models.task import TaskProvenance
from ge_core.ports.runner import RunStatus


def _run_status(rows: list[tuple[RunStatus, bool]]) -> AuthoredRunStatus:
    if any(status is RunStatus.SUCCEEDED and has_trial for status, has_trial in rows):
        return AuthoredRunStatus.COMPLETED
    if any(status in (RunStatus.PENDING, RunStatus.RUNNING) for status, _ in rows):
        return AuthoredRunStatus.RUNNING
    if rows:
        return AuthoredRunStatus.FAILED
    return AuthoredRunStatus.NOT_RUN


async def authored_revision_run_statuses(
    session: AsyncSession,
    revisions: Sequence[tuple[UUID, str, str]],
) -> dict[UUID, AuthoredRunStatus]:
    """The author-run status of each (revision id, Harbor digest, contributor id),
    read in one query however many are asked."""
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
                    Trial.model_name.is_not(None),
                    sa.func.length(sa.func.trim(Trial.model_name)) > 0,
                ),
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
    found: dict[UUID, list[tuple[RunStatus, bool]]] = {
        revision_id: [] for revision_id, _, _ in revisions
    }
    for revision_id, status, has_trial in rows:
        found[revision_id].append((status, has_trial))
    return {revision_id: _run_status(runs) for revision_id, runs in found.items()}


async def authored_revision_run_status(
    session: AsyncSession,
    revision: DraftRevision,
    contributor_id: str,
) -> AuthoredRunStatus:
    """Read the strongest retained author-run fact for one immutable revision."""
    # Kept: review.py and authored_task_run_status both call it, so both share
    # the list's query rather than a second copy of it.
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
    draft_status = AuthoredRunStatus.NOT_RUN
    if task.source_draft_revision_id is not None:
        revision = await session.get(DraftRevision, task.source_draft_revision_id)
        if revision is not None and revision.harbor_digest == task.digest:
            draft_status = await authored_revision_run_status(
                session, revision, task.contributor_id
            )
    rows = (
        await session.execute(
            sa.select(
                JobSubmission.status,
                sa.exists().where(
                    Trial.job_id == JobSubmission.job_id,
                    Trial.task_id == task.task_id,
                    Trial.task_digest == task.digest,
                    Trial.finished_at.is_not(None),
                    Trial.exception_type.is_(None),
                    Trial.model_name.is_not(None),
                    sa.func.length(sa.func.trim(Trial.model_name)) > 0,
                ),
            ).where(
                JobSubmission.kind == "harbor_run",
                JobSubmission.task_id == task.task_id,
                JobSubmission.submitted_by == task.contributor_id,
                JobSubmission.retry_of_trial_id.is_(None),
                ~sa.exists().where(ValidityGateRun.job_id == JobSubmission.job_id),
            )
        )
    ).all()
    task_status = _run_status([(status, has_trial) for status, has_trial in rows])
    for status in (
        AuthoredRunStatus.COMPLETED,
        AuthoredRunStatus.RUNNING,
        AuthoredRunStatus.FAILED,
    ):
        if status in (draft_status, task_status):
            return status
    return AuthoredRunStatus.NOT_RUN
