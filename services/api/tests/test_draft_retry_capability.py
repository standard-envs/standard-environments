"""Draft retry controls follow the same revision scope as retry admission."""

from uuid import uuid4

import pytest

from ge_api.db.tables import DraftRevision, DraftRevisionRun, JobSubmission, TaskDraft
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
ADMIN = "dev-admin"
DIGEST = "sha256:" + "a" * 64


async def _source(session, scope, submitter=OWNER):
    """Persist a failed draft job with current, stale, foreign, or absent scope."""
    job = JobSubmission(
        submitted_by=submitter,
        task_id=None,
        status=RunStatus.FAILED,
        failure_stage="agent",
        failure_reason="runner_transport",
        failure_retryable=True,
        harbor_job_config={"agents": [{"name": "nop"}], "n_attempts": 1},
    )
    session.add(job)
    await session.flush()
    if scope != "absent":
        draft_id, revision_id = uuid4(), uuid4()
        current_id = uuid4() if scope == "stale" else revision_id
        draft_owner = "dev-reviewer" if scope == "foreign" else submitter
        session.add(
            TaskDraft(
                draft_id=draft_id,
                contributor_id=draft_owner,
                org="retry-capability",
                name=str(draft_id),
                current_revision_id=current_id,
            )
        )
        session.add(
            DraftRevision(
                revision_id=revision_id,
                draft_id=draft_id,
                sequence=1,
                manifest_digest=DIGEST,
                harbor_digest=DIGEST,
                created_by=draft_owner,
            )
        )
        if current_id != revision_id:
            session.add(
                DraftRevision(
                    revision_id=current_id,
                    draft_id=draft_id,
                    sequence=2,
                    parent_revision_id=revision_id,
                    manifest_digest=DIGEST,
                    harbor_digest=DIGEST,
                    created_by=draft_owner,
                )
            )
        await session.flush()
        session.add(
            DraftRevisionRun(job_id=job.job_id, revision_id=revision_id, digest=DIGEST)
        )
    await session.flush()
    return job.job_id


@pytest.mark.parametrize("scope", ["current", "stale", "foreign", "absent"])
async def test_runs_retry_capability_requires_current_owned_draft(
    client, session, users, scope
):
    """A draft job needs its submitter's current revision to permit retry."""
    job_id = await _source(session, scope)
    for reader in [OWNER, ADMIN]:
        response = await client.get("/runs", headers=as_user(reader))
        assert response.status_code == 200, response.text
        row = next(
            row for row in response.json()["items"] if row["job_id"] == str(job_id)
        )
        assert row["can_retry_agent"] is (scope == "current" and reader == OWNER)
    if scope != "current":
        refused = await client.post(
            f"/jobs/{job_id}/retry-agent", headers=as_user(OWNER)
        )
        assert refused.status_code == (409 if scope == "absent" else 404), refused.text


async def test_admin_submitter_cannot_retry_foreign_draft(client, session, users):
    """Admin privilege does not bypass draft ownership in agent-retry admission."""
    job_id = await _source(session, "foreign", submitter=ADMIN)
    response = await client.get("/runs", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    row = next(row for row in response.json()["items"] if row["job_id"] == str(job_id))
    assert row["can_retry_agent"] is False
    refused = await client.post(f"/jobs/{job_id}/retry-agent", headers=as_user(ADMIN))
    assert refused.status_code == 404, refused.text
