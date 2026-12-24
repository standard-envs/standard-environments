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
from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    Trial,
    TrialOutcome,
)
from ge_api.services.benchmark_access import (
    open_group,
    private_group,
    unapproved_group,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.task_access import public_benchmark


@dataclass(frozen=True, slots=True)
class Launch:
    """One attempt's agent run: its task family and version, its run group (its job
    outside one), who launched it and when."""

    task: tuple[str, str]
    version: int
    run: UUID
    person: str | None
    started_at: datetime | None
    finished_at: datetime | None
    regrade: bool = False


@dataclass(frozen=True, slots=True)
class Access:
    """What limits who may read a run group: its organization, and each rule that closes
    it to someone."""

    organization: UUID | None
    closed: frozenset[str] = frozenset()


def launched_again(failed: Launch, counted: Iterable[Launch]) -> list[Launch]:
    """The *counted* runs that followed *failed*: the same task, launched by the same
    person in another run group, started once it had ended; none for a regrade."""
    ended = failed.finished_at
    # A deleted account leaves None, which names nobody: two of them are no match.
    if failed.regrade or ended is None or failed.person is None:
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


def as_open(failed: Access, counted: Access) -> bool:
    """Whether everyone who may read the *counted* run group may read the *failed* one,
    so adding it to a board hides that board from none of its readers."""
    return (
        failed.organization == counted.organization and failed.closed <= counted.closed
    )


async def launches(session: AsyncSession, trials: Iterable[str]) -> dict[str, Launch]:
    """Each of *trials*' `Launch`, a regrade's being that of the run it grades."""
    wanted = TrialOutcome.trial_id == sa.any_(uuid_array(map(UUID, trials)))
    root = sa.orm.aliased(Trial, name="launched_trial")
    # Review (a job in two run groups gives two rows) does not hold: a launch and a
    # retry each write a new job, for their own run group alone.
    member = group_job_membership(
        job_ids=sa.select(TrialOutcome.root_agent_job_id).where(wanted)
    )
    rows = await session.execute(
        sa.select(
            TrialOutcome.trial_id,
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            TrialOutcome.task_version,
            sa.func.coalesce(member.c.group_id, JobSubmission.job_id),
            JobSubmission.submitted_by,
            root.started_at,
            root.finished_at,
            TrialOutcome.trial_id != TrialOutcome.root_trial_id,
        )
        .join(root, root.trial_id == TrialOutcome.root_trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.root_agent_job_id)
        .outerjoin(member, member.c.job_id == JobSubmission.job_id)
        .where(wanted)
    )
    return {str(trial): Launch((org, name), *rest) for trial, org, name, *rest in rows}


async def run_access(session: AsyncSession, runs: Iterable[UUID]) -> dict[UUID, Access]:
    """The `Access` of each run group among *runs*; on a public benchmark no
    organization limits who reads one (`shared_group`)."""
    public = (
        sa.exists()
        .where(
            CustomBenchmark.benchmark_id == RunGroup.custom_benchmark_id,
            public_benchmark(),
        )
        .correlate_except(CustomBenchmark)
    )
    rules = {
        "owner": RunGroup.owner_only,
        "private": private_group(),
        "review": unapproved_group(),
        "organization": sa.and_(RunGroup.organization_id.is_not(None), ~open_group()),
    }
    rows = await session.execute(
        sa.select(
            RunGroup.group_id,
            RunGroup.organization_id,
            public.label("public"),
            *(rule.label(name) for name, rule in rules.items()),
        ).where(RunGroup.group_id == sa.any_(uuid_array(runs)))
    )
    found = {}
    for run, organization, everyone, *held in rows:
        closed = {name for name, shut in zip(rules, held, strict=True) if shut}
        found[run] = (
            Access(None, frozenset(closed - {"organization"}))
            if everyone
            else Access(organization, frozenset(closed))
        )
    return found
