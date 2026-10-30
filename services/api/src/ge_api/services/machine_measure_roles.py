"""Project captured machine measures without assigning numeric human preference."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobSubmission,
    RunGroupTask,
    RunGroupTaskRevision,
    Trial,
    TrialOutcome,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.task_storage import task_storage_reachable
from ge_core.bundle import LegacyTarballBundle, read_bundle_files
from ge_core.human_review import resolve_machine_result_role
from ge_core.ports.storage import ObjectStorage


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


MACHINE_MEASURE_CONFIG_KEY = "ge_machine_measure"


async def capture_task_machine_measure(
    storage: ObjectStorage, archive_digest: str | None, task_digest: str, *, draft: bool
) -> dict[str, str] | None:
    """Capture declarations from the exact submitted task or draft bundle."""
    if archive_digest is None:
        return None
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, archive_digest, ("task.toml",))
        config = tomllib.loads(files["task.toml"].decode("utf-8"))
    except (
        FileNotFoundError,
        LegacyTarballBundle,
        KeyError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ):
        return None
    return {
        "executed_task_digest": task_digest,
        "role": resolve_machine_result_role(config),
        "context_origin": "captured_draft" if draft else "captured_task",
    }


async def trial_machine_contexts(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, dict[str, str]]:
    """Resolve a bounded trial batch from frozen group or standalone lineage."""
    if not trial_ids:
        return {}
    role, origin = _trial_machine_context_expressions(
        sa.func.coalesce(TrialOutcome.root_agent_job_id, Trial.job_id),
        Trial.task_id,
        Trial.task_digest,
        root_trial_id=TrialOutcome.root_trial_id,
    )
    rows = await session.execute(
        sa.select(Trial.trial_id, role, origin)
        .select_from(Trial)
        .outerjoin(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(Trial.trial_id.in_(list(trial_ids)))
    )
    return {
        trial_id: {"role": role, "context_origin": origin}
        for trial_id, role, origin in rows
        if origin != "legacy"
    }


async def trial_machine_roles(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, str]:
    """Return captured roles for consumers that do not project context origins."""
    return {
        trial_id: context["role"]
        for trial_id, context in (
            await trial_machine_contexts(session, trial_ids)
        ).items()
    }


def task_score_clause(samples: Any) -> Any:
    """Treat old sample CTEs without a captured role as task-score evidence."""
    role = samples.c.get("machine_result_role")
    return sa.true() if role is None else role == "task_score"


def quality_mean(samples: Any) -> Any:
    """Do not average a population containing distinct machine-measure roles."""
    return sa.case(
        (sa.func.bool_and(task_score_clause(samples)), sa.func.avg(samples.c.reward))
    )


def _trial_machine_context_expressions(
    root_job_id: Any,
    task_id: Any,
    task_digest: Any,
    *,
    root_trial_id: Any = None,
    group_id: Any = None,
) -> tuple[Any, Any]:
    """Give group context precedence and match standalone captures to output bytes."""
    jobs = group_job_membership()
    member = sa.orm.aliased(RunGroupTask, name="measure_role_slot")
    if root_trial_id is not None:
        root = sa.orm.aliased(Trial, name="measure_output_trial")
        root_task = (
            sa.select(root.task_id)
            .where(root.trial_id == root_trial_id)
            .correlate_except(root)
            .scalar_subquery()
        )
        root_digest = (
            sa.select(root.task_digest)
            .where(root.trial_id == root_trial_id)
            .correlate_except(root)
            .scalar_subquery()
        )
        task_id = sa.func.coalesce(root_task, task_id)
        task_digest = sa.func.coalesce(root_digest, task_digest)
    membership = sa.select(1).select_from(jobs).where(jobs.c.job_id == root_job_id)
    has_group = membership.correlate_except(jobs).exists()
    source = membership.join(
        member, sa.and_(member.group_id == jobs.c.group_id, member.task_id == task_id)
    )
    if group_id is not None:
        source = source.where(jobs.c.group_id == group_id)
    integrity = (
        source.where(
            captured_machine_role(member, task_digest) == "execution_integrity"
        )
        .correlate_except(jobs, member)
        .exists()
    )
    # A role-only task_score has no marker distinguishing it from legacy groups.
    captured_group = (
        source.where(
            sa.or_(
                member.review_snapshot["executed_task_digest"].astext == task_digest,
                captured_machine_role(member, task_digest) == "execution_integrity",
            )
        )
        .correlate_except(jobs, member)
        .exists()
    )
    submitted = sa.orm.aliased(JobSubmission, name="measure_role_submission")
    capture = submitted.harbor_job_config[MACHINE_MEASURE_CONFIG_KEY]
    standalone = sa.select(submitted).where(
        submitted.job_id == root_job_id,
        # External imports cannot attest server-captured metadata.
        submitted.orchestration == "temporal",
        capture["executed_task_digest"].astext == task_digest,
        capture["context_origin"].astext.in_(("captured_task", "captured_draft")),
        ~has_group,
    )
    standalone_integrity = (
        standalone.where(capture["role"].astext == "execution_integrity")
        .correlate_except(submitted)
        .exists()
    )
    origin = (
        standalone.with_only_columns(capture["context_origin"].astext)
        .correlate_except(submitted)
        .scalar_subquery()
    )
    return (
        sa.case(
            (integrity, "execution_integrity"),
            (standalone_integrity, "execution_integrity"),
            else_="task_score",
        ),
        sa.case(
            (captured_group, "captured_group"), else_=sa.func.coalesce(origin, "legacy")
        ),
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
    return _trial_machine_context_expressions(
        root_job_id,
        task_id,
        task_digest,
        root_trial_id=root_trial_id,
        group_id=group_id,
    )[0]
