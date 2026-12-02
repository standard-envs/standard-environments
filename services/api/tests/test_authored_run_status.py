"""An authored revision must be exercised before it enters review."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    Job,
    JobSubmission,
    Trial,
)
from ge_api.schemas import JobSubmitRequest
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


async def _job(
    session,
    revision: DraftRevision,
    *,
    status: RunStatus,
    submitted_by: str = OWNER.user_id,
    successful_trial: bool = False,
    model_name: str = "openai/gpt-5.6-terra",
) -> JobSubmission:
    job = JobSubmission(
        kind="harbor_run",
        submitted_by=submitted_by,
        status=status,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add_all(
        [
            Job(job_id=job.job_id, harbor_payload={}),
            DraftRevisionRun(
                job_id=job.job_id,
                revision_id=revision.revision_id,
                digest=revision.harbor_digest,
            ),
        ]
    )
    if successful_trial:
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name="authored-revision-smoke",
                task_name="authoring/revision-smoke",
                task_digest=revision.harbor_digest,
                agent_name="codex",
                model_name=model_name,
                submitted_by=submitted_by,
                credential_source=CredentialSource.UNKNOWN,
                finished_at=datetime.now(UTC),
                harbor_payload={},
            )
        )
    await session.flush()
    return job


def test_job_request_accepts_exactly_one_task_or_draft_revision_subject() -> None:
    draft_id, revision_id = uuid4(), uuid4()

    request = JobSubmitRequest(
        draft_id=draft_id,
        expected_revision_id=revision_id,
        agents=["codex"],
    )

    assert request.task_id is None
    assert request.draft_id == draft_id
    with pytest.raises(ValidationError):
        JobSubmitRequest(agents=["codex"])
    with pytest.raises(ValidationError):
        JobSubmitRequest(
            task_id=uuid4(),
            draft_id=draft_id,
            expected_revision_id=revision_id,
            agents=["codex"],
        )
