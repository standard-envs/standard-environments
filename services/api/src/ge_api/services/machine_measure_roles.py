"""Project captured machine measures without assigning numeric human preference."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunGroupTask, RunGroupTaskRevision, Trial, TrialOutcome
from ge_api.services.run_group_membership import group_job_membership


def machine_measure_projection(
    *,
    reward: float | None,
    role: str = "task_score",
    solved: bool | None = None,
    status: str = "scored",
    context_origin: str = "legacy",
) -> dict[str, Any]:
    """Retain the raw machine value and expose quality only for task-score roles."""
    role = "execution_integrity" if role == "execution_integrity" else "task_score"
    return {
        "source": "machine",
        "role": role,
        "label": "Execution integrity"
        if role == "execution_integrity"
        else "Machine result",
        "value": reward,
        "status": status,
        "solved": solved,
        "quality_value": reward if role == "task_score" else None,
        "context_origin": context_origin,
    }


def captured_machine_role(member: Any, executed_digest: Any) -> Any:
    """Match an explicit frozen role to its exact reviewed or role-only output bytes."""
    revision = sa.orm.aliased(RunGroupTaskRevision, name="measure_role_revision")
    draft_digest = (
        sa.select(revision.revision_digest)
        .where(
            revision.group_id == member.group_id,
            revision.task_id == member.task_id,
        )
        .correlate_except(revision)
        .scalar_subquery()
    )
    expected = sa.func.coalesce(
        member.review_snapshot["executed_task_digest"].astext,
        draft_digest,
        member.task_digest,
    )
    return sa.case(
        (
            sa.and_(
                expected == executed_digest,
                member.machine_result_role == "execution_integrity",
            ),
            "execution_integrity",
        ),
        else_="task_score",
    )


async def trial_machine_roles(
    session: AsyncSession,
    trial_ids: Sequence[UUID],
) -> dict[UUID, str]:
    """Resolve a bounded authorized trial batch from frozen launch lineage."""
    if not trial_ids:
        return {}
    jobs = group_job_membership()
    member = sa.orm.aliased(RunGroupTask, name="measure_role_slot")
    root = sa.orm.aliased(Trial, name="measure_output_trial")
    output_digest = sa.func.coalesce(root.task_digest, Trial.task_digest)
    output_task_id = sa.func.coalesce(root.task_id, Trial.task_id)
    rows = await session.execute(
        sa.select(
            Trial.trial_id,
            sa.case(
                (
                    sa.func.bool_or(
                        captured_machine_role(member, output_digest)
                        == "execution_integrity"
                    ),
                    "execution_integrity",
                ),
                else_="task_score",
            ),
        )
        .select_from(Trial)
        .outerjoin(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .outerjoin(root, root.trial_id == TrialOutcome.root_trial_id)
        .join(
            jobs,
            jobs.c.job_id
            == sa.func.coalesce(TrialOutcome.root_agent_job_id, Trial.job_id),
        )
        .join(
            member,
            sa.and_(
                member.group_id == jobs.c.group_id, member.task_id == output_task_id
            ),
        )
        .where(
            Trial.trial_id.in_(list(trial_ids)),
            sa.or_(
                member.review_snapshot["executed_task_digest"].astext == output_digest,
                captured_machine_role(member, output_digest) == "execution_integrity",
            ),
        )
        .group_by(Trial.trial_id)
    )
    return {trial_id: role for trial_id, role in rows}


def task_score_clause(samples: Any) -> Any:
    """Treat old sample CTEs without a captured role as task-score evidence."""
    role = samples.c.get("machine_result_role")
    return sa.true() if role is None else role == "task_score"


def quality_mean(samples: Any) -> Any:
    """Do not average a population containing distinct machine-measure roles."""
    return sa.case(
        (sa.func.bool_and(task_score_clause(samples)), sa.func.avg(samples.c.reward))
    )


def trial_machine_role_expression(
    root_job_id: Any,
    task_id: Any,
    task_digest: Any,
    *,
    root_trial_id: Any = None,
    group_id: Any = None,
) -> Any:
    """Resolve the frozen output role when later grading uses changed task bytes."""
    jobs = group_job_membership()
    member = sa.orm.aliased(RunGroupTask, name="measure_role_slot")
    root = sa.orm.aliased(Trial, name="measure_output_trial")
    source = sa.select(1).select_from(jobs)
    if root_trial_id is not None:
        source = source.outerjoin(root, root.trial_id == root_trial_id)
        task_id = sa.func.coalesce(root.task_id, task_id)
        task_digest = sa.func.coalesce(root.task_digest, task_digest)
    source = source.join(
        member, sa.and_(member.group_id == jobs.c.group_id, member.task_id == task_id)
    )
    if group_id is not None:
        source = source.where(jobs.c.group_id == group_id)
    integrity = (
        source.where(
            jobs.c.job_id == root_job_id,
            captured_machine_role(member, task_digest) == "execution_integrity",
        )
        .correlate_except(jobs, member, root)
        .exists()
    )
    return sa.case((integrity, "execution_integrity"), else_="task_score")
