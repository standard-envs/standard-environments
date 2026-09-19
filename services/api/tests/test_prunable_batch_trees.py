"""445 S5: which leftover batch trees the one-off cleanup may delete."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

from ge_api.db.tables import Job, JobSubmission
from ge_api.services.run_outputs import prunable_batch_trees
from ge_core.ports.runner import RunStatus

DIGEST = "sha256:" + "a" * 64


async def _job(
    session,
    runs: Path,
    *,
    lane: str = "gcpbatch",
    status: RunStatus = RunStatus.SUCCEEDED,
    ingested: bool = True,
    grader_digest: str | None = DIGEST,
) -> UUID:
    """The shape the GCP runner leaves: `<runs>/<job>/handle.json` beside the phase
    trees, `output_dir` inside the grader tree, digests in the durable handle."""
    job_id = uuid4()
    job_dir = runs / str(job_id)
    for phase in ("agent", "grader"):
        out = job_dir / phase / "jobs" / str(job_id)
        out.mkdir(parents=True)
        (out / "result.json").write_text("{}" + " " * 1022)
    (job_dir / "handle.json").write_text("{}")
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-contributor",
            status=status,
            environment=lane,
            harbor_job_config={},
            output_dir=str(job_dir / "grader" / "jobs" / str(job_id)),
            external_ref=json.dumps(
                {
                    "bucket": "ge-dev-batch",
                    "project": "ge-dev",
                    "agent": {"output_digest": DIGEST},
                    "grader": {"output_digest": grader_digest},
                }
            ),
        )
    )
    await session.flush()
    if ingested:
        session.add(Job(job_id=job_id, harbor_payload={}, n_total_trials=1))
    await session.flush()
    return job_id


async def test_only_finished_ingested_batch_trees_with_a_bucket_copy_are_prunable(
    session, users, tmp_path
) -> None:
    runs = tmp_path / "runs"
    prunable = await _job(session, runs)
    await _job(session, runs, status=RunStatus.RUNNING)
    await _job(session, runs, ingested=False)  # recover it first; S4 then discards it
    await _job(session, runs, grader_digest=None)  # its grader tree has no other copy
    await _job(session, runs, lane="docker")  # the run folder is this lane's record

    trees = await prunable_batch_trees(session)

    assert [tree.job_id for tree in trees] == [prunable]
    assert trees[0].job_dir == runs / str(prunable)
    assert trees[0].size_bytes == 2 * 1024


async def test_a_tree_whose_bucket_copy_cannot_be_confirmed_is_never_prunable(
    session, users, tmp_path
) -> None:
    """Review finding 9 (445): a recorded digest says a copy was shipped, not that it
    is still there; `--apply` would have deleted the only copy left."""
    from ge_core.adapters.local_storage import LocalFileStorage

    runs = tmp_path / "runs"
    kept = await _job(session, runs)
    bucket = LocalFileStorage(tmp_path / "bucket")  # holds neither phase's object

    async def lane_output_storage(job, phase: str):
        return bucket

    assert (
        await prunable_batch_trees(session, lane_output_storage=lane_output_storage)
        == []
    )
    assert (runs / str(kept) / "grader").is_dir()

    source = tmp_path / "shipped"
    source.mkdir()
    (source / "result.json").write_text("{}")
    shipped = await bucket.put_dir_layered(source)
    job = await session.get(JobSubmission, kept)
    job.external_ref = json.dumps(
        {
            "bucket": "ge-dev-batch",
            "project": "ge-dev",
            "agent": {"output_digest": shipped.digest},
            "grader": {"output_digest": shipped.digest},
        }
    )
    await session.flush()

    trees = await prunable_batch_trees(session, lane_output_storage=lane_output_storage)
    assert [tree.job_id for tree in trees] == [kept]
