"""SN-U14 runtime guard: control-plane flows write nothing to disk outside the
test's object store, in any thread (`ge_api.testing.recorded_disk_writes`)."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from ge_api.testing import as_user, recorded_disk_writes, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def test_the_recorder_reports_a_write_in_any_thread_but_not_the_store(
    tmp_path: Path,
) -> None:
    """A write from a worker thread is caught; the store and reads are not."""
    store = tmp_path / "blobs"
    store.mkdir()
    (tmp_path / "read.txt").write_text("x")

    with recorded_disk_writes(store) as writes:
        await asyncio.to_thread((tmp_path / "scratch.txt").write_text, "x")
        (store / "object").write_bytes(b"x")
        (tmp_path / "read.txt").read_text()

    assert writes == [f"open {os.path.realpath(tmp_path / 'scratch.txt')}"]


async def test_an_upload_writes_nothing_to_disk(
    client, users, bundle_storage, tmp_path: Path
) -> None:
    """A bundle past Starlette's 1 MiB in-memory spool streams to the store."""
    from ge_api.services.bundles import archive_dir

    root = write_bundle(tmp_path / "upload")
    (root / "environment" / "world.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    body = archive_dir(root)
    assert len(body) > 1024 * 1024

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        response = await client.post(
            "/bundles",
            files={"bundle": ("b.tar.gz", body, "application/gzip")},
            headers=as_user("dev-contributor"),
        )

    assert response.status_code == 201, response.text
    assert writes == []


async def test_fork_and_draft_edits_write_nothing_to_disk(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Draft seed, edit, gate copy, revert, fork and fork draft stay in the store."""
    from test_no_local_task_data import _apex_root

    from ge_api.services import authoring
    from ge_api.services.bundles import ingest_bundle
    from ge_api.services.forks import fork_task

    owner = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    root = _apex_root(tmp_path / "base", "apex-agents/base")
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        draft = await authoring.create_or_resume_draft(
            session, bundle_storage, owner, task.task_id
        )
        edited = await authoring.write_draft_file(
            session,
            bundle_storage,
            owner,
            draft.draft_id,
            "instruction.md",
            "Edited instruction.\n",
            expected_revision=draft.current_revision_id,
        )
        await authoring.seed_draft_gate_projection(
            session, bundle_storage, owner, draft.draft_id, edited.current_revision_id
        )
        await authoring.revert_draft(
            session,
            bundle_storage,
            owner,
            draft.draft_id,
            draft.current_revision_id,
            expected_revision=edited.current_revision_id,
        )
        await fork_task(session, bundle_storage, owner, task, name="forked")
        await authoring.create_or_resume_fork_draft(
            session, bundle_storage, owner, task.task_id, name="base-fork"
        )

    assert writes == []


async def test_task_tree_file_and_workspace_routes_write_nothing_to_disk(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """The authoring reads of a stored task never stage it on this host."""
    from ge_api.services.bundles import ingest_bundle

    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(
            session, bundle_storage, owner, write_bundle(tmp_path / "t"), layered=True
        )
    ).task
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    headers = as_user(users["contributor"])

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        responses = [
            await client.get(f"/tasks/{task.task_id}/tree", headers=headers),
            await client.get(
                f"/tasks/{task.task_id}/file",
                params={"path": "instruction.md"},
                headers=headers,
            ),
            await client.get(f"/tasks/{task.task_id}/workspace", headers=headers),
        ]

    assert [r.status_code for r in responses] == [200, 200, 200], [
        r.text for r in responses
    ]
    assert writes == []


async def test_a_batch_trials_artifact_and_log_routes_write_nothing_to_disk(
    client, session, users, tmp_path: Path, api_app
) -> None:
    """Every artifact route of a gcpbatch trial, and its job's logs, read the lane
    bucket and write nothing here."""
    from test_trial_artifacts_api import RUNNER, _run, _task, _write_output_file

    from ge_api.db.tables import JobProviderPhase, JobSubmission
    from ge_core.adapters.local_storage import LocalFileStorage

    task = await _task(session, name="guarded", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    local_output = Path(job.output_dir)
    _write_output_file(local_output / trial.trial_name, payload=b"from the bucket\n")
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(local_output.parent.parent)
    job.environment = "gcpbatch"
    job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    await session.flush()
    shutil.rmtree(local_output.parent.parent)

    async def lane_output_storage(job, phase: str):
        """The job's lane bucket."""
        return lane_bucket

    api_app.state.lane_output_storage = lane_output_storage
    base = f"/trials/{trial.trial_id}"
    headers = as_user(RUNNER)
    try:
        with recorded_disk_writes(
            tmp_path / "lane-bucket", tmp_path / "blobs"
        ) as writes:
            served = [
                await client.get(f"{base}/artifacts", headers=headers),
                await client.get(
                    f"{base}/artifacts/artifacts/final.md", headers=headers
                ),
                await client.get(
                    f"{base}/artifacts/artifacts/final.md/download", headers=headers
                ),
            ]
            others = [
                await client.get(
                    f"{base}/artifacts/projected-transcript", headers=headers
                ),
                await client.get(f"{base}/files", headers=headers),
                await client.get(
                    f"{base}/files/content",
                    params={"path": "harbor.log"},
                    headers=headers,
                ),
                await client.get(
                    f"{base}/files/download",
                    params={"path": "harbor.log"},
                    headers=headers,
                ),
                await client.get(f"{base}/files/archive", headers=headers),
                await client.get(f"/jobs/{job.job_id}/logs", headers=headers),
            ]
    finally:
        del api_app.state.lane_output_storage

    assert [r.status_code for r in served] == [200, 200, 200], [r.text for r in served]
    assert all(r.status_code < 500 for r in others), [
        (r.request.url.path, r.status_code, r.text[:200]) for r in others
    ]
    assert writes == []
