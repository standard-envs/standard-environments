"""Which failed attempts someone launched again as a separate run: the one rule behind
an Analyze board's retry cost, its added outcomes and its export."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import JobSubmission, RunGroup, Trial, TrialOutcome
from ge_api.services.benchmark_access import private_group, unapproved_group
from ge_api.services.run_group_membership import group_job_membership


@dataclass(frozen=True, slots=True)
class Launch:
    """One attempt's agent run: its task family, its run group (its job outside one),
    who launched it, when, and what limits who may read that run group."""

    task: tuple[str, str]
    run: UUID
    person: str
    started_at: datetime | None
    finished_at: datetime | None
    regrade: bool = False
    closed: bool = False
    organization: UUID | None = None


def launched_again(failed: Launch, counted: Iterable[Launch]) -> list[Launch]:
    """The *counted* runs that followed *failed*: the same task, launched by the same
    person in another run group, started once it had ended; none for a regrade."""
    ended = failed.finished_at
    if failed.regrade or ended is None:
        return []
    return [
        run
        for run in counted
        if run.task == failed.task
        and run.person == failed.person
        and run.run != failed.run
        and run.started_at is not None
        and run.started_at >= ended
    ]


def as_open(failed: Launch, counted: Launch) -> bool:
    """Whether everyone who may read *counted*'s run group may read *failed*'s, so
    adding it to a board hides that board from none of its readers."""
    return (counted.closed or not failed.closed) and (
        failed.organization == counted.organization
    )


async def launches(session: AsyncSession, trials: Iterable[str]) -> dict[str, Launch]:
    """Each of *trials*' `Launch`, a regrade's being that of the run it grades."""
    wanted = TrialOutcome.trial_id == sa.any_(uuid_array(map(UUID, trials)))
    root = sa.orm.aliased(Trial, name="launched_trial")
    member = group_job_membership(
        job_ids=sa.select(TrialOutcome.root_agent_job_id).where(wanted)
    )
    rows = await session.execute(
        sa.select(
            TrialOutcome.trial_id,
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            sa.func.coalesce(member.c.group_id, JobSubmission.job_id),
            JobSubmission.submitted_by,
            root.started_at,
            root.finished_at,
            TrialOutcome.trial_id != TrialOutcome.root_trial_id,
            sa.func.coalesce(sa.or_(private_group(), unapproved_group()), False),
            RunGroup.organization_id,
        )
        .join(root, root.trial_id == TrialOutcome.root_trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.root_agent_job_id)
        .outerjoin(member, member.c.job_id == JobSubmission.job_id)
        .outerjoin(RunGroup, RunGroup.group_id == member.c.group_id)
        .where(wanted)
    )
    return {
        str(trial): Launch((org, name), run, person, *rest)
        for trial, org, name, run, person, *rest in rows
    }
