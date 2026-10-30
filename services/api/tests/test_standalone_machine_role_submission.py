"""Ordinary task and draft launches capture machine roles from their exact bundles."""

import json
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_corpus_ingest import write_job, write_trial
from test_private_versions import _write

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.bundles import ingest_bundle
from ge_api.services.ingest import ingest_job
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

OWNER = "dev-contributor"


@pytest.mark.parametrize("draft", [False, True])
async def test_standalone_submission_captures_exact_task_bytes(
    client, session, users, bundle_storage, tmp_path, draft
):
    """Ordinary task and draft submissions freeze their own CAS declaration."""
    principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    if draft:
        created = await client.post(
            "/drafts",
            json={"org": OWNER, "name": "integrity-draft"},
            headers=as_user(OWNER),
        )
        assert created.status_code in (200, 201), created.text
        body = created.json()
        opened = await client.get(
            f"/drafts/{body['draft_id']}/files/task.toml", headers=as_user(OWNER)
        )
        written = await _write(
            client,
            body,
            "task.toml",
            opened.json()["content"]
            + '\n[metadata.ge]\nmachine_result_role = "execution_integrity"\n',
        )
        assert written.status_code == 200, written.text
        revision = written.json()["current"]
        payload = {
            "draft_id": body["draft_id"],
            "expected_revision_id": revision["revision_id"],
        }
        digest = revision["harbor_digest"]
    else:
        bundle = write_bundle(tmp_path / "standalone")
        task_toml = bundle / "task.toml"
        task_toml.write_text(
            task_toml.read_text()
            + '\n[metadata.ge]\nmachine_result_role = "execution_integrity"\n'
        )
        task = (await ingest_bundle(session, bundle_storage, principal, bundle)).task
        task.review_metadata = {
            "metadata": {"ge": {"machine_result_role": "task_score"}}
        }
        await session.flush()
        payload = {"task_id": str(task.task_id)}
        digest = task.digest
    response = await client.post(
        "/jobs", json={**payload, "agents": ["nop"]}, headers=as_user(OWNER)
    )
    assert response.status_code == 202, response.text
    submitted = await session.get(JobSubmission, UUID(response.json()["job_id"]))
    assert submitted.harbor_job_config["ge_machine_measure"] == {
        "executed_task_digest": digest,
        "role": "execution_integrity",
        "context_origin": "captured_draft" if draft else "captured_task",
    }
    replay = await client.post(
        "/jobs", json={**payload, "agents": ["nop"]}, headers=as_user(OWNER)
    )
    assert replay.status_code == 202, replay.text
    assert replay.json()["job_id"] == response.json()["job_id"]


async def test_completed_job_import_strips_uploaded_machine_role_capture(
    session, users, bundle_storage, tmp_path
):
    """An imported config cannot impersonate a server-captured task declaration."""
    from ge_api.services.machine_measure_roles import trial_machine_contexts

    digest = "sha256:" + "c" * 64
    job_dir = write_job(tmp_path / "uploaded-job")
    write_trial(job_dir, trial_name="alpha__aaa", task_name="alpha", task_digest=digest)
    config_path = job_dir / "config.json"
    original = json.loads(config_path.read_text())
    config_path.write_text(
        json.dumps(
            {
                **original,
                "ge_machine_measure": {
                    "executed_task_digest": digest,
                    "role": "execution_integrity",
                    "context_origin": "captured_task",
                },
            }
        )
    )
    report = await ingest_job(
        session,
        bundle_storage,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        job_dir,
    )
    assert report.ingested == 1
    submission = await session.get(JobSubmission, report.job_id)
    assert submission.orchestration == "external"
    assert submission.harbor_job_config == original
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == report.job_id))
    assert trial.task_digest == digest
    assert await trial_machine_contexts(session, [trial.trial_id]) == {}
