"""Retagging a stack's job rows at cutover, so the new stack's
dispatcher and sweeps adopt them."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobSubmission
from ge_api.services.job_deployment import retag_job_deployment
from ge_core.ports.runner import RunStatus


def _row(deployment: str, status: RunStatus) -> JobSubmission:
    return JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=status,
        harbor_job_config={},
        deployment=deployment,
    )


async def _deployments(session, rows: list[JobSubmission]) -> dict:
    result = await session.execute(
        sa.select(JobSubmission.job_id, JobSubmission.deployment).where(
            JobSubmission.job_id.in_([row.job_id for row in rows])
        )
    )
    return dict(result.tuples().all())


async def test_retag_moves_every_row_of_one_deployment_and_nothing_else(
    session, users
) -> None:
    failed = _row("local", RunStatus.FAILED)
    finished = _row("local", RunStatus.SUCCEEDED)
    other = _row("local-djb", RunStatus.PENDING)
    session.add_all([failed, finished, other])
    await session.flush()

    report = await retag_job_deployment(session, source="local", target="prod")

    assert (report.rows, report.active) == (2, 0)
    assert await _deployments(session, [failed, finished, other]) == {
        failed.job_id: "prod",
        finished.job_id: "prod",
        other.job_id: "local-djb",
    }


async def test_a_row_still_in_flight_refuses_the_retag(session, users) -> None:
    """Its workflow and runtime belong to the source stack, which must drain it."""
    running = _row("local", RunStatus.RUNNING)
    finished = _row("local", RunStatus.SUCCEEDED)
    session.add_all([running, finished])
    await session.flush()

    with pytest.raises(ValueError, match="drain"):
        await retag_job_deployment(session, source="local", target="prod")

    assert await _deployments(session, [running, finished]) == {
        running.job_id: "local",
        finished.job_id: "local",
    }


async def test_a_dry_run_counts_without_changing_a_row(session, users) -> None:
    row = _row("local", RunStatus.PENDING)
    session.add(row)
    await session.flush()

    report = await retag_job_deployment(
        session, source="local", target="prod", dry_run=True
    )

    assert (report.rows, report.active) == (1, 1)
    assert await _deployments(session, [row]) == {row.job_id: "local"}


@pytest.mark.parametrize(("source", "target"), [("prod", "prod"), ("", "prod")])
async def test_a_retag_to_itself_or_from_nothing_is_refused(
    session, users, source: str, target: str
) -> None:
    with pytest.raises(ValueError):
        await retag_job_deployment(session, source=source, target=target)


async def test_an_unsealed_image_build_refuses_the_retag(session, users) -> None:
    """Its progress is sealed from the source stack's disk by image-build recovery."""
    build = _row("local", RunStatus.SUCCEEDED)
    build.kind = "image_build"
    build.output_dir = "/laptop/runs/build-1"
    session.add(build)
    await session.flush()

    with pytest.raises(ValueError, match="drain"):
        await retag_job_deployment(session, source="local", target="prod")
