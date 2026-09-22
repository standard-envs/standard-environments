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


@pytest.mark.parametrize("leftover", ["secrets", ".secrets.orphan-3f9a", "evidence"])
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


async def test_a_dry_run_reports_a_folder_the_real_run_would_refuse(
    session, users, tmp_path
) -> None:
    """PR 451 Codex/CodeRabbit: the dry run said "would upload" for a folder whose
    `secrets/` makes `ship_run_folder` refuse it."""
    job_id = uuid4()
    job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    (job_dir / "secrets").mkdir()
    await _docker_job(session, job_id, output_dir)

    report = await backfill_docker_run_outputs(
        session, LocalFileStorage(tmp_path / "cas"), dry_run=True
    )

    assert report.uploaded_job_ids == []
    assert report.failed_job_ids == [job_id]


async def test_a_limit_counts_uploads_not_rows_this_host_cannot_ship(
    session, users, tmp_path
) -> None:
    """PR 451 Codex P1: 1,203 real Docker rows are CLI imports (`bundle_path` under
    `trial-artifacts`), sorted ahead of a run folder; `--limit 1` never reached it."""
    imported, native = UUID(int=1), UUID(int=2)
    snapshot = tmp_path / "bundles" / "trial-artifacts" / f"sha256-{'c0' * 32}"
    snapshot.mkdir(parents=True)
    await _docker_job(session, imported, snapshot)
    _, output_dir = _write_run_folder(tmp_path, native)
    await _docker_job(session, native, output_dir)

    report = await backfill_docker_run_outputs(
        session, LocalFileStorage(tmp_path / "cas"), limit=1
    )

    assert report.uploaded_job_ids == [native]


async def test_one_job_whose_row_cannot_be_committed_does_not_stop_the_pass(
    session, users, tmp_path, monkeypatch
) -> None:
    """PR 451 CodeRabbit: a commit failure escaped the loop and ended the command."""
    first, second = UUID(int=3), UUID(int=4)
    for job_id in (first, second):
        _, output_dir = _write_run_folder(tmp_path, job_id)
        await _docker_job(session, job_id, output_dir)
    await session.commit()
    commit, calls = session.commit, []

    async def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database unreachable")
        await commit()

    monkeypatch.setattr(session, "commit", flaky)
    report = await backfill_docker_run_outputs(
        session, LocalFileStorage(tmp_path / "cas")
    )

    assert report.failed_job_ids == [first]
    assert report.uploaded_job_ids == [second]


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


async def test_remove_shipped_frees_a_verified_folder_and_reports_bytes(
    session, users, tmp_path
) -> None:
    from ge_api.services.docker_output_backfill import remove_shipped_docker_run_outputs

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
    on_disk_bytes = sum(f.stat().st_size for f in job_dir.rglob("*") if f.is_file())

    report = await remove_shipped_docker_run_outputs(session, storage)

    assert report.considered == 1
    assert report.removed_job_ids == [job_id]
    assert report.bytes_freed == on_disk_bytes
    assert report.skipped_job_ids == []
    assert not job_dir.exists()


async def test_remove_shipped_honours_the_limit(session, users, tmp_path) -> None:
    """`--limit 1` must free one folder, not every eligible one (CodeRabbit)."""
    from ge_api.services.docker_output_backfill import remove_shipped_docker_run_outputs

    storage = LocalFileStorage(tmp_path / "cas")
    dirs = []
    for job_id in sorted((uuid4(), uuid4())):
        job_dir, output_dir = _write_run_folder(tmp_path, job_id)
        await _docker_job(session, job_id, output_dir)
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
        dirs.append(job_dir)
    await session.flush()

    report = await remove_shipped_docker_run_outputs(session, storage, limit=1)

    assert report.considered == 1
    assert len(report.removed_job_ids) == 1
    assert sum(not d.exists() for d in dirs) == 1


async def test_remove_shipped_dry_run_removes_nothing(session, users, tmp_path) -> None:
    from ge_api.services.docker_output_backfill import remove_shipped_docker_run_outputs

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

    report = await remove_shipped_docker_run_outputs(session, storage, dry_run=True)

    assert report.removed_job_ids == [job_id]
    assert report.bytes_freed > 0
    assert job_dir.is_dir()


async def test_remove_shipped_skips_a_job_with_no_shipped_row(
    session, users, tmp_path
) -> None:
    """No `grader` row at all -- never a candidate, so it's never even seen."""
    from ge_api.services.docker_output_backfill import remove_shipped_docker_run_outputs

    job_id = uuid4()
    job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    await _docker_job(session, job_id, output_dir)
    storage = LocalFileStorage(tmp_path / "cas")

    report = await remove_shipped_docker_run_outputs(session, storage)

    assert report.considered == 0
    assert report.removed_job_ids == []
    assert job_dir.is_dir()


async def test_remove_shipped_skips_a_digest_absent_from_the_bucket(
    session, users, tmp_path
) -> None:
    """A row exists, but this deployment's bucket never confirms the digest --
    never remove the only copy of an upload that never really landed."""
    from ge_api.services.docker_output_backfill import remove_shipped_docker_run_outputs

    job_id = uuid4()
    job_dir, output_dir = _write_run_folder(tmp_path, job_id)
    await _docker_job(session, job_id, output_dir)
    session.add(
        JobProviderPhase(
            job_id=job_id,
            phase="grader",
            provider="docker",
            external_job_name=str(job_id),
            output_digest="sha256:" + "0" * 64,
        )
    )
    await session.flush()
    storage = LocalFileStorage(tmp_path / "cas")

    report = await remove_shipped_docker_run_outputs(session, storage)

    assert report.considered == 1
    assert report.removed_job_ids == []
    assert report.skipped_job_ids == [job_id]
    assert job_dir.is_dir()
