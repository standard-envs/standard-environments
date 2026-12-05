"""Run visibility as audience keys names exactly the runs the old predicate did, for
every kind of reader and every way a run is shared, hidden or graded."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
)
from skill2env_support import add_generation, stamp_historical_unapproved_tasks
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    JobSubmission,
    Skill2EnvTaskOrigin,
    Task,
)
from ge_api.services.benchmark_access import shared_job
from ge_api.services.run_visibility import (
    job_visible_to,
)
from ge_api.services.trial_policy import completed_graded_run
from ge_api.services.visibility import job_evidence_allowed, ran_a_draft, returned_fork
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


def _old_job_visible_to(principal: Principal | None) -> sa.ColumnElement[bool]:
    """`job_visible_to` as it stood before audience keys, verbatim: the oracle."""
    generated = (
        sa.exists()
        .where(
            Skill2EnvTaskOrigin.task_id == JobSubmission.task_id,
            Skill2EnvTaskOrigin.security_approved_at.is_(None),
        )
        .correlate(JobSubmission)
    )
    draft = ran_a_draft(JobSubmission.job_id).correlate(JobSubmission)
    if principal is None:
        return sa.and_(
            sa.exists()
            .where(
                Task.task_id == JobSubmission.task_id,
                sa.or_(Task.visibility == TaskVisibility.BENCHMARK, returned_fork()),
            )
            .correlate(JobSubmission),
            completed_graded_run(),
            JobSubmission.purged_at.is_(None),
            job_evidence_allowed(principal),
            ~generated,
            ~draft,
        )
    if principal.is_admin:
        return job_evidence_allowed(principal)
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
                    returned_fork(),
                ),
            )
        )
        .correlate(JobSubmission)
    )
    return sa.and_(
        job_evidence_allowed(principal),
        sa.or_(
            own,
            shared_job(principal, JobSubmission.job_id),
            sa.and_(public_task, ~generated, ~draft),
        ),
    )


READER = "dev-lab"
VIEWERS = {
    "visitor": None,
    "grant-less account": Principal(user_id="runs-keys-nobody", role=Role.CONTRIBUTOR),
    "benchmark owner": Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
    "benchmark grantee": Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
    "published-benchmark reader": Principal(user_id=READER, role=Role.LAB),
    "operator": Principal(user_id=ADMIN, role=Role.ADMIN),
}


def _sql(clause: sa.ColumnElement[bool]) -> str:
    """The Postgres text of a job read filtered by *clause*, values inlined."""
    statement = sa.select(JobSubmission.job_id).where(clause)
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.mark.parametrize("viewer", ["visitor", "grant-less account", "operator"])
def test_the_rule_sends_the_sql_the_old_predicate_sent(viewer):
    """Hot reads keep their SQL shape except for the migrated origin lookup."""
    principal = VIEWERS[viewer]
    expected = _sql(_old_job_visible_to(principal)).replace(
        "FROM skill2env_task_origins \n"
        "WHERE skill2env_task_origins.task_id = job_submissions.task_id AND "
        "skill2env_task_origins.security_approved_at IS NULL",
        "FROM tasks \nWHERE tasks.task_id = job_submissions.task_id AND "
        "tasks.generated_origin = 'unapproved'",
    )
    assert _sql(job_visible_to(principal)) == expected


async def _origin(session, *tasks: Task, approved: bool) -> None:
    """Mark *tasks* as Skill2Env output, security-approved or not."""
    generation = await add_generation(session, OWNER)
    if approved:
        for task in tasks:
            task.generated_origin = "approved"
    else:
        await stamp_historical_unapproved_tasks(session, *tasks)
    session.add_all(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
            security_approved_at=datetime.now(UTC) if approved else None,
        )
        for task in tasks
    )
    await session.flush()


STATES = [
    "view",
    "withdrawn",
    "published",
    "published, archived",
    "published, deleting",
    "successor readable",
    "successor in benchmark",
    "another's successor in benchmark",
]


#: The viewers with an account row, so a stored list.
STORED = ["benchmark owner", "benchmark grantee", "published-benchmark reader"]
