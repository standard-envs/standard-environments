"""A job's next step, derived from its row alone: the workflow's only state machine."""

from __future__ import annotations

from datetime import datetime

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus
from ge_worker.workflows.payloads import JobState, Phase

#: PENDING holds the workflow resolves before the row may wait for capacity.
PREPARE_WAIT_REASONS = frozenset({"image_publish", "sandbox_preflight", "runner_image"})

TERMINAL_STATUSES = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def phase_of(row: JobSubmission | None, now: datetime) -> JobState:
    """Precedence is the order below: a missing row or terminal status wins, then
    Harbor's own terminal proof, then cancellation: an ended run has no VM to stop."""
    if row is None or row.status in TERMINAL_STATUSES:
        return JobState(Phase.DONE)
    if row.terminal_status is not None:
        return JobState(Phase.TERMINALIZE)
    if row.cancel_requested_at is not None:
        return JobState(Phase.CANCEL)
    if row.status is RunStatus.RUNNING:
        return JobState(Phase.POLL if row.external_ref is not None else Phase.LAUNCH)
    if row.available_at > now:
        return JobState(Phase.WAIT, not_before=row.available_at)
    if row.wait_reason in PREPARE_WAIT_REASONS:
        return JobState(Phase.PREPARE)
    return JobState(Phase.ADMIT)


__all__ = [
    "PREPARE_WAIT_REASONS",
    "TERMINAL_STATUSES",
    "JobState",
    "Phase",
    "phase_of",
]
