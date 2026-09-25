"""Shared visibility predicate for persisted run jobs.

Kept separate from ``services.runs`` so dataset aggregates can use the exact
same audience rule without creating a runs <-> dataset_reads import cycle.
"""

from __future__ import annotations

import sqlalchemy as sa

from ge_api.db.tables import JobSubmission, Task
from ge_api.services.trial_policy import completed_graded_run
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal

HARBOR_RUN_KIND = "harbor_run"


def job_visible_to(principal: Principal | None) -> sa.ColumnElement[bool]:
    """Jobs submitted by the caller, or jobs attached to a public task.

    A visitor (None) sees only completed, graded runs of benchmark tasks."""
    if principal is None:
        return sa.and_(
            sa.exists()
            .where(
                Task.task_id == JobSubmission.task_id,
                Task.visibility == TaskVisibility.BENCHMARK,
            )
            .correlate(JobSubmission),
            completed_graded_run(),
        )
    if principal.is_admin:
        return sa.true()
    own = JobSubmission.submitted_by == principal.user_id
    # Load-bearing: an outer query may join Task; this correlate keeps the
    # EXISTS's Task local instead of binding it to that outer FROM.
    public_task = (
        sa.exists()
        .where(
            sa.and_(
                Task.task_id == JobSubmission.task_id,
                sa.or_(
                    Task.visibility == TaskVisibility.BENCHMARK,
                    sa.and_(
                        Task.visibility == TaskVisibility.LISTED,
                        Task.state == ReviewState.ACCEPTED,
                    ),
                ),
            )
        )
        .correlate(JobSubmission)
    )
    return sa.or_(own, public_task)
