"""457: catch up a docker job whose worker never shipped its folder."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

from ge_api.services.run_outputs import local_run_folder


def _write_run_folder(tmp_path: Path, job_id: UUID) -> tuple[Path, Path]:
    """The shape `LocalHarborRunner.job_dir` writes: `jobs/<job_id>` beside
    `harbor.log`, as `GcpBatchRunner` ships it. Returns (job_dir, output_dir)."""
    job_dir = tmp_path / "runs" / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (output_dir / "result.json").write_text("{}")
    (job_dir / "harbor.log").write_text("harbor: done\n")
    return job_dir, output_dir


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
