"""Retain regrade sources and reclaim only unreferenced imported evidence."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from owned_run_deletion_feedback_support import (
    admit,
    preview,
    replacement_trial,
)
from owned_run_deletion_feedback_support import (
    evidence as evidence,
)
from test_content_store_sweep import _tree

from ge_api.db.tables import JobSubmission
from ge_api.services import owned_run_deletion as deletion
from ge_api.services.content_store_sweep import (
    purged_job_manifest_digests,
    sweep_content_store,
)
from ge_api.services.run_outputs import job_output_reference
from ge_api.services.trial_artifacts import resolve_trial_artifacts
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize("operation", ["preview", "confirmation"])
async def test_completed_regrade_keeps_agent_source_for_another_retry(
    evidence, operation
):
    """A retained replacement protects its root at both deletion boundaries."""
    token = await preview(evidence)
    await replacement_trial(evidence)
    async with evidence.factory() as session:
        with pytest.raises(ValueError, match="select only|selected runs changed"):
            if operation == "preview":
                await deletion.preview_owned_deletion(
                    session, "owner", [evidence.source_id]
                )
            else:
                await deletion.delete_owned_runs(
                    session,
                    "owner",
                    token,
                    live_relay_store=None,
                    data_root=evidence.root,
                )
        await session.rollback()
        source = await session.get(JobSubmission, evidence.source_id)
        assert source.purged_at is None
        retry = await admit(evidence, session, "lineage")
        assert retry.source_agent_job_id == evidence.source_id
        assert retry.status is RunStatus.PENDING


async def test_purged_import_never_opens_private_projection(evidence, monkeypatch):
    """The private-original shortcut checks the tombstone before any CAS lookup."""
    stored = await evidence.storage.put_dir_layered(evidence.root)
    exists = AsyncMock(wraps=evidence.storage.exists)
    monkeypatch.setattr(evidence.storage, "exists", exists)
    async with evidence.factory() as session:
        job = await session.get(JobSubmission, evidence.source_id)
        job.output_dir = task_reference(stored.digest)
        job.harbor_job_config = {
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": stored.digest,
            }
        }
        job.purged_at = datetime.now(UTC)
        await session.commit()
        assert (
            await resolve_trial_artifacts(
                session,
                Principal(user_id="owner", role=Role.CONTRIBUTOR),
                evidence.trial_id,
                storage=evidence.storage,
                secrets=None,
            )
            is None
        )
    exists.assert_not_awaited()


@pytest.mark.parametrize("spelling", ["cas", "legacy_path"])
@pytest.mark.parametrize("shared", [False, True])
async def test_imported_snapshot_tombstone_blocks_reads_and_preserves_shared_cas(
    session, users, tmp_path, spelling, shared
):
    """Actual owner deletion prevents reads; the existing sweep protects live roots."""
    storage = LocalFileStorage(tmp_path / "cas")
    public = await storage.put_dir_layered(
        _tree(tmp_path / "public", ("trial/result.json", b"public"))
    )
    private = await storage.put_dir_layered(
        _tree(tmp_path / "private", ("trial/secret.txt", b"private"))
    )
    output = (
        task_reference(public.digest)
        if spelling == "cas"
        else "/srv/trial-artifacts/" + public.digest.replace(":", "-")
    )
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by="dev-contributor",
        kind="harbor_run",
        status=RunStatus.SUCCEEDED,
        environment="docker",
        output_dir=output,
        harbor_job_config={
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": private.digest,
                "public_snapshot_digest": public.digest,
            }
        },
    )
    session.add(job)
    if shared:
        session.add(
            JobSubmission(
                submitted_by="dev-reviewer",
                kind="harbor_run",
                status=RunStatus.SUCCEEDED,
                environment="docker",
                output_dir=output,
                harbor_job_config=job.harbor_job_config,
            )
        )
    await session.flush()
    assert (
        await job_output_reference(
            session, job, default_storage=storage, lane_output_storage=None
        )
        is not None
    )
    item = await deletion.preview_owned_deletion(
        session, "dev-contributor", [job.job_id]
    )
    outcome = await deletion.delete_owned_runs(
        session,
        "dev-contributor",
        item["preview_token"],
        live_relay_store=None,
        data_root=tmp_path,
    )
    assert outcome["deleted_job_ids"] == [job.job_id]
    assert job.purged_at is not None
    assert (
        await job_output_reference(
            session, job, default_storage=storage, lane_output_storage=None
        )
        is None
    )
    assert set(await purged_job_manifest_digests(session, job.job_id)) == {
        public.digest,
        private.digest,
    }
    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )
    for digest in (public.digest, private.digest):
        assert (digest in report.deleted) is (not shared)
        assert await storage.exists(digest) is shared
