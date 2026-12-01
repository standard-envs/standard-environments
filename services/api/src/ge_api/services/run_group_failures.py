"""A failed child's execution and the attempt whose evidence named its error."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Trial
from ge_api.services.sandbox_stage import SandboxPhase
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, exception_detail
from ge_core.ports.runner import RunStatus


def failed_execution(
    states: Sequence[ChildJobState], jobs: Sequence[UUID]
) -> tuple[ChildJobState, UUID] | None:
    """The failed execution and its job at one index: error text first, then a
    stored stage or reason; None if neither, and a cancelled sibling loses."""
    failed = [i for i, state in enumerate(states) if state.status is RunStatus.FAILED]
    index = next((i for i in failed if states[i].last_error is not None), None)
    if index is None:
        index = next(
            (
                i
                for i in failed
                if states[i].failure_stage is not None
                or states[i].failure_reason is not None
            ),
            None,
        )
    return (states[index], jobs[index]) if index is not None else None


class FailureTrialEvidence(NamedTuple):
    """One trial's stored failure text, as the query returns it."""

    trial_id: UUID
    attempt_message: str | None
    exception_type: str | None
    exception_message: str | None


def matching_failure_trial(
    rows: Sequence[FailureTrialEvidence], error: str
) -> UUID | None:
    """The first trial whose stored failure names *error*, or the lone trial, in
    the writer's `(started_at, trial_id)` order."""
    ids = [
        row.trial_id
        for row in rows
        if row.attempt_message == error
        or (
            row.exception_type is not None
            and exception_detail(
                row.exception_type, {"exception_message": row.exception_message}
            )
            == error
        )
    ]
    if ids:
        return ids[0]
    return rows[0].trial_id if len(rows) == 1 else None


def matching_exception_trial(
    rows: Sequence[FailureTrialEvidence], error: str
) -> UUID | None:
    """The first trial whose stored exception detail names *error*; no lone fallback."""
    for row in rows:
        if (
            row.exception_type is not None
            and exception_detail(
                row.exception_type, {"exception_message": row.exception_message}
            )
            == error
        ):
            return row.trial_id
    return None


async def failure_trials(
    session: AsyncSession, failures: Mapping[UUID, str]
) -> dict[UUID, UUID]:
    """Each failed job's evidence trial: the attempt's text first, then an
    exception-only trial when no attempt names the error."""
    if not failures:
        return {}
    matched: dict[UUID, UUID] = {}
    attempts: dict[UUID, list[FailureTrialEvidence]] = defaultdict(list)
    for job_id, trial_id, attempt_message in (
        await session.execute(
            sa.select(
                Trial.job_id,
                Trial.trial_id,
                Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"].astext,
            )
            .where(Trial.job_id.in_(list(failures)))
            .order_by(Trial.job_id, Trial.started_at, Trial.trial_id)
        )
    ).tuples():
        if job_id is not None:
            attempts[job_id].append(
                FailureTrialEvidence(trial_id, attempt_message, None, None)
            )
    for job_id, error in failures.items():
        found = matching_failure_trial(attempts.get(job_id, []), error)
        if found is not None:
            matched[job_id] = found
    missing = {
        job_id: error for job_id, error in failures.items() if job_id not in matched
    }
    if not missing:
        return matched
    exceptions: dict[UUID, list[FailureTrialEvidence]] = defaultdict(list)
    for job_id, trial_id, exception_type, exception_message in (
        await session.execute(
            sa.select(
                Trial.job_id,
                Trial.trial_id,
                Trial.exception_type,
                Trial.harbor_payload["exception_info"]["exception_message"].astext,
            )
            .where(
                Trial.job_id.in_(list(missing)),
                Trial.harbor_payload[ATTEMPT_FAILURE_KEY]["message"].astext.is_(None),
            )
            .order_by(Trial.job_id, Trial.started_at, Trial.trial_id)
        )
    ).tuples():
        if job_id is not None:
            exceptions[job_id].append(
                FailureTrialEvidence(trial_id, None, exception_type, exception_message)
            )
    for job_id, error in missing.items():
        found = matching_exception_trial(exceptions.get(job_id, []), error)
        if found is not None:
            matched[job_id] = found
    return matched


async def viewer_failure_trials(
    session: AsyncSession,
    failures: Mapping[UUID, str],
    visible: sa.ColumnElement[bool],
) -> dict[UUID, UUID]:
    """`failure_trials` matched over every trial, minus any match *visible* does not
    admit; a hidden match is dropped, never replaced by a visible trial."""
    # Review: "fold the viewer clause into the one failure query" was shown invalid:
    # `run_list_rows` and `run_groups` read that query and match over every trial, and
    # this read runs only for ids a match named, by primary key.
    matched = await failure_trials(session, failures)
    if not matched:
        return {}
    shown = set(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.trial_id.in_(set(matched.values())), visible
            )
        )
    )
    return {job_id: trial for job_id, trial in matched.items() if trial in shown}


class ChildJobState(NamedTuple):
    """One current execution of a child: its status, error and that error's trace."""

    status: RunStatus
    terminal_status: RunStatus | None
    last_error: str | None
    failure_stage: SandboxPhase | None
    failure_reason: str | None
