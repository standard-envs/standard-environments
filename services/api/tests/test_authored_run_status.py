"""An authored revision must be exercised before it enters review."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    Job,
    JobSubmission,
    Submission,
    TaskDraft,
    Trial,
)
from ge_api.schemas import JobSubmitRequest
from ge_api.services.authored_runs import (
    authored_revision_run_status,
    authored_task_run_status,
)
from ge_api.services.authoring import (
    create_or_resume_fork_draft,
    create_or_resume_new_draft,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, parameter_counts, statement_log, write_bundle
from ge_core.models.market import CredentialSource
from ge_core.models.review import AuthoredRunStatus, ReviewState
from ge_core.models.task import TaskProvenance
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














async def _new_drafts(
    client, names: list[str], user: str = OWNER.user_id
) -> list[dict]:
    """Create one new-task draft per name through the route; their responses."""
    made = []
    for name in names:
        response = await client.post(
            "/drafts",
            headers=as_user(user),
            json={"org": f"org-{user}", "name": name, "description": ""},
        )
        assert response.status_code == 200, response.text
        made.append(response.json())
    return made






