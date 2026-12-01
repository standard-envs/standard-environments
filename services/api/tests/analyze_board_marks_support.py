"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from custom_benchmark_rounds_api_support import OWNER
from sqlalchemy import event

from ge_api.db.tables import JobSubmission


@contextmanager
def _statements(session) -> Iterator[list[str]]:
    """Every statement sent on *session*'s connection while the block runs."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        """Keep the statement's text."""
        seen.append(statement)

    target = session.bind.sync_connection
    event.listen(target, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(target, "before_cursor_execute", record)


async def _trialless_job(session, task, status):
    """A harbor job of the task's family with no trial, as a cancelled launch leaves."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    return job
