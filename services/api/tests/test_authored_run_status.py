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


async def test_exact_draft_revision_moves_through_run_lifecycle(
    session, users, bundle_storage
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="authoring",
        name="run-before-submit",
    )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    assert revision is not None
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.NOT_RUN
    )

    active = await _job(session, revision, status=RunStatus.RUNNING)
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.RUNNING
    )

    active.status = RunStatus.FAILED
    await session.flush()
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.FAILED
    )

    await _job(
        session,
        revision,
        status=RunStatus.SUCCEEDED,
        successful_trial=True,
        model_name=" ",
    )
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.FAILED
    )

    await _job(
        session,
        revision,
        status=RunStatus.SUCCEEDED,
        successful_trial=True,
    )
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.COMPLETED
    )


async def test_other_users_and_stale_revisions_do_not_complete_current_draft(
    session, users, bundle_storage
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="authoring",
        name="exact-revision-only",
    )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    assert revision is not None
    await _job(
        session,
        revision,
        status=RunStatus.SUCCEEDED,
        submitted_by="dev-lab",
        successful_trial=True,
    )
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.NOT_RUN
    )

    successor = DraftRevision(
        revision_id=uuid4(),
        draft_id=revision.draft_id,
        parent_revision_id=revision.revision_id,
        sequence=revision.sequence + 1,
        manifest_digest="sha256:" + "ab" * 32,
        harbor_digest="sha256:" + "cd" * 32,
        created_by=OWNER.user_id,
    )
    session.add(successor)
    await session.flush()
    assert (
        await authored_revision_run_status(session, successor, OWNER.user_id)
        is AuthoredRunStatus.NOT_RUN
    )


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


async def test_owner_can_queue_the_exact_current_draft_revision(
    client, session, users, bundle_storage
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="authoring",
        name="queued-clone-run",
    )

    response = await client.post(
        "/jobs",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
            "agents": ["nop"],
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["task_id"] is None
    assert response.json()["draft_revision_id"] == str(draft.current_revision_id)
    linked = await session.get(DraftRevisionRun, response.json()["job_id"])
    assert linked is not None
    assert linked.revision_id == draft.current_revision_id
    assert linked.digest == draft.harbor_digest


async def test_draft_run_refuses_another_user_and_a_stale_revision(
    client, session, users, bundle_storage
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="authoring",
        name="private-current-run",
    )
    body = {
        "draft_id": str(draft.draft_id),
        "expected_revision_id": str(draft.current_revision_id),
        "agents": ["nop"],
    }

    hidden = await client.post("/jobs", headers=as_user(users["lab"]), json=body)
    admin = await client.post("/jobs", headers=as_user(users["admin"]), json=body)
    stale = await client.post(
        "/jobs",
        headers=as_user(users["contributor"]),
        json={**body, "expected_revision_id": str(uuid4())},
    )

    assert hidden.status_code == 404
    assert admin.status_code == 404
    assert admin.json()["detail"] == f"no draft {draft.draft_id}"
    assert stale.status_code == 409
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevisionRun))
        == 0
    )


async def test_draft_edit_racing_sandbox_resolution_refuses_stale_enqueue(
    client, session, users, bundle_storage, monkeypatch
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="authoring",
        name="enqueue-race",
    )

    async def edit_before_enqueue(*args, **kwargs):
        del args, kwargs
        row = await session.get(TaskDraft, draft.draft_id)
        assert row is not None
        successor = DraftRevision(
            revision_id=uuid4(),
            draft_id=row.draft_id,
            parent_revision_id=row.current_revision_id,
            sequence=2,
            manifest_digest="sha256:" + "ef" * 32,
            harbor_digest="sha256:" + "12" * 32,
            created_by=OWNER.user_id,
        )
        session.add(successor)
        await session.flush()
        row.current_revision_id = successor.revision_id
        await session.flush()
        return "docker", {}

    monkeypatch.setattr("ge_api.routers.jobs.resolve_sandbox", edit_before_enqueue)
    response = await client.post(
        "/jobs",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
            "agents": ["nop"],
        },
    )

    assert response.status_code == 409, response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevisionRun))
        == 0
    )


async def test_agent_retry_preserves_the_exact_authored_revision(
    client, session, users, bundle_storage
) -> None:
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        OWNER,
        org="authoring",
        name="retry-clone-run",
    )
    created = await client.post(
        "/jobs",
        headers=as_user(users["contributor"]),
        json={
            "draft_id": str(draft.draft_id),
            "expected_revision_id": str(draft.current_revision_id),
            "agents": ["nop"],
        },
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, created.json()["job_id"])
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.flush()

    retried = await client.post(
        f"/jobs/{source.job_id}/retry-agent",
        headers=as_user(users["contributor"]),
    )

    assert retried.status_code == 202, retried.text
    linked = await session.get(DraftRevisionRun, retried.json()["job_id"])
    assert linked is not None
    assert linked.revision_id == draft.current_revision_id
    assert retried.json()["draft_revision_id"] == str(draft.current_revision_id)


async def test_original_benchmark_is_not_authored_but_contributed_task_requires_run(
    session, users, bundle_storage, tmp_path
) -> None:
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            OWNER,
            write_bundle(tmp_path / "authored-status-task"),
        )
    ).task

    assert await authored_task_run_status(session, task) is AuthoredRunStatus.NOT_RUN
    task.provenance = TaskProvenance.BENCHMARK_REFERENCE
    await session.flush()
    assert (
        await authored_task_run_status(session, task)
        is AuthoredRunStatus.NOT_APPLICABLE
    )


async def test_cloning_is_authoring_and_parent_run_does_not_complete_the_fork(
    session, users, bundle_storage, tmp_path
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            OWNER,
            write_bundle(tmp_path / "clone-parent"),
        )
    ).task
    parent.provenance = TaskProvenance.BENCHMARK_REFERENCE
    parent_job = JobSubmission(
        kind="harbor_run",
        submitted_by=OWNER.user_id,
        task_id=parent.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(parent_job)
    await session.flush()
    session.add(Job(job_id=parent_job.job_id, harbor_payload={}))
    await session.flush()
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=parent_job.job_id,
            task_id=parent.task_id,
            trial_name="parent-smoke",
            task_name=parent.qualified_name,
            task_digest=parent.digest,
            agent_name="codex",
            model_name="openai/gpt-5.6-terra",
            submitted_by=OWNER.user_id,
            credential_source=CredentialSource.UNKNOWN,
            finished_at=datetime.now(UTC),
            harbor_payload={},
        )
    )
    await session.flush()

    fork = await create_or_resume_fork_draft(
        session,
        bundle_storage,
        OWNER,
        parent.task_id,
        name="authored-clone",
    )
    revision = await session.get(DraftRevision, fork.draft.current_revision_id)

    assert revision is not None
    assert fork.draft.forked_from_digest == parent.digest
    assert (
        await authored_revision_run_status(session, revision, OWNER.user_id)
        is AuthoredRunStatus.NOT_RUN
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


async def test_the_drafts_list_reads_the_same_whatever_the_number_of_drafts(
    client, session, users
) -> None:
    """One draft and five drafts run the same statements with the same parameters."""
    await _new_drafts(client, ["a"])
    with statement_log(session) as one, parameter_counts(session) as one_params:
        first = await client.get("/drafts", headers=as_user(OWNER.user_id))
    await _new_drafts(client, ["b", "c", "d", "e"])
    with statement_log(session) as many, parameter_counts(session) as many_params:
        listed = await client.get("/drafts", headers=as_user(OWNER.user_id))

    assert [len(first.json()), len(listed.json())] == [1, 5]
    assert len(many) == len(one)
    assert many_params == one_params


async def test_each_listed_draft_carries_its_own_state_and_run_status(
    client, session, users
) -> None:
    """A run, or a submission, on one draft's revision never shows on another's."""
    done, running, quiet = await _new_drafts(client, ["done", "running", "quiet"])
    other = (await _new_drafts(client, ["theirs"], user="dev-reviewer"))[0]
    revisions = {
        name: await session.get(DraftRevision, UUID(draft["current"]["revision_id"]))
        for name, draft in [
            ("done", done),
            ("running", running),
            ("quiet", quiet),
            ("theirs", other),
        ]
    }
    await _job(
        session,
        revisions["done"],
        status=RunStatus.SUCCEEDED,
        successful_trial=True,
    )
    await _job(session, revisions["running"], status=RunStatus.RUNNING)
    await _job(
        session,
        revisions["quiet"],
        status=RunStatus.SUCCEEDED,
        submitted_by="dev-lab",
        successful_trial=True,
    )
    await _job(
        session,
        revisions["theirs"],
        status=RunStatus.SUCCEEDED,
        submitted_by="dev-reviewer",
        successful_trial=True,
    )
    held = Submission(
        draft_revision_id=revisions["quiet"].revision_id,
        contributor_id=OWNER.user_id,
        state=ReviewState.SUBMITTED,
    )
    session.add(held)
    await session.flush()

    listed = await client.get("/drafts", headers=as_user(OWNER.user_id))

    assert listed.status_code == 200, listed.text
    seen = {
        item["name"]: (
            item["author_run_status"],
            item["state"],
            item["submission_id"],
        )
        for item in listed.json()
    }
    assert seen == {
        "done": (AuthoredRunStatus.COMPLETED.value, ReviewState.DRAFT.value, None),
        "running": (AuthoredRunStatus.RUNNING.value, ReviewState.DRAFT.value, None),
        "quiet": (
            AuthoredRunStatus.NOT_RUN.value,
            ReviewState.SUBMITTED.value,
            str(held.submission_id),
        ),
    }


async def test_run_statuses_pair_each_revision_with_its_own_contributor(
    session, users, bundle_storage
) -> None:
    """A run by one contributor never counts for another's revision in the same call."""
    from ge_api.services.authored_runs import authored_revision_run_statuses

    mine = await create_or_resume_new_draft(
        session, bundle_storage, OWNER, org="authoring", name="mine"
    )
    theirs = await create_or_resume_new_draft(
        session,
        bundle_storage,
        Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR),
        org="authoring-theirs",
        name="theirs",
    )
    mine_revision = await session.get(DraftRevision, mine.current_revision_id)
    theirs_revision = await session.get(DraftRevision, theirs.current_revision_id)
    assert mine_revision is not None and theirs_revision is not None
    await _job(
        session,
        mine_revision,
        status=RunStatus.SUCCEEDED,
        submitted_by="dev-reviewer",
        successful_trial=True,
    )
    await _job(
        session,
        theirs_revision,
        status=RunStatus.SUCCEEDED,
        submitted_by="dev-reviewer",
        successful_trial=True,
    )

    with statement_log(session) as statements:
        found = await authored_revision_run_statuses(
            session,
            [
                (mine_revision.revision_id, mine_revision.harbor_digest, OWNER.user_id),
                (
                    theirs_revision.revision_id,
                    theirs_revision.harbor_digest,
                    "dev-reviewer",
                ),
            ],
        )

    assert found == {
        mine_revision.revision_id: AuthoredRunStatus.NOT_RUN,
        theirs_revision.revision_id: AuthoredRunStatus.COMPLETED,
    }
    assert len(statements) == 1
