"""457: catch up a docker job whose worker never shipped its folder."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_api.services.docker_output_backfill import backfill_docker_run_outputs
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


async def test_backfill_uploads_a_folder_with_no_phase_row(
    session, users, tmp_path
) -> None:
    job_id = uuid4()
    job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    await _docker_job(session, job_id, output_dir)
    storage = LocalFileStorage(tmp_path / "cas")

    report = await backfill_docker_run_outputs(session, storage)

    assert report.considered == 1
    assert report.uploaded_job_ids == [job_id]
    assert report.skipped_job_ids == []
    row = await _phase_row(session, job_id)
    assert row is not None
    assert row.provider == "docker"
    assert row.external_job_name == str(job_id)
    assert row.output_digest is not None
    assert await storage.exists(row.output_digest)


async def test_backfill_skips_a_job_that_already_has_a_row(
    session, users, tmp_path
) -> None:
    job_id = uuid4()
    job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    await _docker_job(session, job_id, output_dir)
    storage = LocalFileStorage(tmp_path / "cas")
    shipped = await storage.put_dir_layered(job_dir)
    session.add(
        JobProviderPhase(
            job_id=job_id,
            phase="grader",
            provider="docker",
            external_job_name=str(job_id),
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    waiting = uuid4()
    _, waiting_output = _write_run_folder(tmp_path, waiting)
    await _docker_job(session, waiting, waiting_output)

    # A shipped job is not a candidate, so `--limit 1` reaches the one still waiting.
    report = await backfill_docker_run_outputs(session, storage, limit=1)

    assert report.considered == 1
    assert report.uploaded_job_ids == [waiting]
    assert report.skipped_job_ids == []


async def test_backfill_dry_run_uploads_nothing(session, users, tmp_path) -> None:
    job_id = uuid4()
    _job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    await _docker_job(session, job_id, output_dir)
    storage = LocalFileStorage(tmp_path / "cas")

    report = await backfill_docker_run_outputs(session, storage, dry_run=True)

    assert report.uploaded_job_ids == [job_id]
    row = await _phase_row(session, job_id)
    assert row is None
    assert list((tmp_path / "cas").rglob("*")) == []


async def test_backfill_leaves_a_cli_imported_job_and_the_bundle_store_alone(
    session, users, tmp_path
) -> None:
    """A CLI import's `output_dir` is a snapshot (`bundle_path` under
    `trial-artifacts`), two levels below the bundle store, not a run folder."""
    job_id = uuid4()
    snapshot = tmp_path / "bundles" / "trial-artifacts" / f"sha256-{'c0' * 32}"
    snapshot.mkdir(parents=True)
    (snapshot / "result.json").write_text("{}")
    (tmp_path / "bundles" / "tasks").mkdir()
    (tmp_path / "bundles" / "tasks" / "another-task.tar").write_text("not this job's")
    await _docker_job(session, job_id, snapshot)
    storage = LocalFileStorage(tmp_path / "cas")

    report = await backfill_docker_run_outputs(session, storage)

    assert report.uploaded_job_ids == []
    assert report.skipped_job_ids == [job_id]
    assert await _phase_row(session, job_id) is None


@pytest.mark.parametrize("leftover", ["secrets", ".secrets.orphan-3f9a"])
async def test_a_run_folder_still_holding_credentials_is_never_uploaded(
    session, users, tmp_path, leftover
) -> None:
    """`LocalHarborRunner` keeps agent credentials in `<job_dir>/secrets`, renamed
    `.secrets.orphan-<hex>` mid-removal; a failed cleanup leaves either behind."""
    job_id = uuid4()
    job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    (job_dir / leftover).mkdir()
    (job_dir / leftover / "CODEX_AUTH_JSON").write_text("not a real credential")
    await _docker_job(session, job_id, output_dir)
    storage = LocalFileStorage(tmp_path / "cas")

    report = await backfill_docker_run_outputs(session, storage)

    assert report.failed_job_ids == [job_id]
    assert await _phase_row(session, job_id) is None
    assert not (tmp_path / "cas").exists() or not any((tmp_path / "cas").rglob("*"))
