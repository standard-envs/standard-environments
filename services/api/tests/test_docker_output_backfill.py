"""457: catch up a docker job whose worker never shipped its folder."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_api.services.docker_output_backfill import backfill_docker_run_outputs
from ge_api.services.run_outputs import local_run_folder
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.ports.runner import RunStatus


async def _phase_row(session, job_id: UUID) -> JobProviderPhase | None:
    return await session.scalar(
        sa.select(JobProviderPhase).where(
            JobProviderPhase.job_id == job_id, JobProviderPhase.phase == "grader"
        )
    )


def _write_run_folder(tmp_path: Path, job_id: UUID) -> tuple[Path, Path]:
    """The shape `LocalHarborRunner.job_dir` writes: `jobs/<job_id>` beside
    `harbor.log`, as `GcpBatchRunner` ships it. Returns (job_dir, output_dir)."""
    job_dir = tmp_path / "runs" / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (output_dir / "result.json").write_text("{}")
    (job_dir / "harbor.log").write_text("harbor: done\n")
    return job_dir, output_dir


async def _docker_job(
    session, job_id: UUID, output_dir: Path, *, status=RunStatus.SUCCEEDED
) -> None:
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-contributor",
            status=status,
            environment="docker",
            harbor_job_config={},
            output_dir=str(output_dir),
        )
    )
    await session.flush()


















def test_a_run_folder_is_absolute_and_named_for_its_job(tmp_path) -> None:
    """PR 451 CodeRabbit: `jobs/<id>` resolved to `.`, and `/other/jobs/<id>` to a
    folder `LocalHarborRunner.job_dir` (`<work_dir>/<job_id>`) never wrote."""
    from types import SimpleNamespace

    job_id = uuid4()
    for output_dir in (
        f"jobs/{job_id}",
        str(tmp_path / "other" / "jobs" / str(job_id)),
    ):
        job = SimpleNamespace(job_id=job_id, output_dir=output_dir)
        assert local_run_folder(job) is None
    real = tmp_path / str(job_id) / "jobs" / str(job_id)
    job = SimpleNamespace(job_id=job_id, output_dir=str(real))
    assert local_run_folder(job) == tmp_path / str(job_id)










