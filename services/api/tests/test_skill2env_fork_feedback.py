"""Approved generated forks retain private, unapproved version lineage."""

import io
import json
import zipfile
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    Skill2EnvGeneration,
    Skill2EnvSource,
    Skill2EnvTaskOrigin,
    Task,
    TaskShare,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.plugins.skill2env.contracts import (
    GENERATION_KIND,
    PASSING_VALIDATION_SUMMARY,
    CandidateResult,
    GenerationInput,
)
from ge_core.plugins.skill2env.sources import preview_upload
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"


async def _accepted_parent(session, storage, root, name, *, generated):
    """Store task bytes with complete source, job, generation and origin lineage."""
    parent = (
        await ingest_bundle(
            session,
            storage,
            Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
            write_bundle(root / name, name=f"acme/{name}"),
            layered=True,
            provenance=TaskProvenance.CONTRIBUTED
            if generated
            else TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    if generated:
        upload = io.BytesIO()
        with zipfile.ZipFile(upload, "w") as archive:
            archive.writestr(
                "sample/SKILL.md",
                "---\nname: sample\ndescription: Repair files\n---\n"
                "Repair the seeded file.\n",
            )
        (snapshot,) = await preview_upload(storage, upload.getvalue())
        source = Skill2EnvSource(
            owner_id=OWNER,
            manifest_digest=snapshot.manifest_digest,
            snapshot=snapshot.model_dump(mode="json"),
        )
        session.add(source)
        await session.flush()
        request = GenerationInput(job_id=uuid4(), owner_id=OWNER, source=snapshot)
        job = JobSubmission(
            job_id=request.job_id,
            kind=GENERATION_KIND,
            submitted_by=OWNER,
            status=RunStatus.SUCCEEDED,
            environment="docker",
            max_attempts=1,
            harbor_job_config={"skill2env": request.model_dump(mode="json")},
        )
        session.add(job)
        await session.flush()
        evidence = await storage.put_bytes(
            json.dumps(dict(PASSING_VALIDATION_SUMMARY)).encode()
        )
        candidate = CandidateResult(
            variant=0,
            task_name=parent.qualified_name,
            status="retained",
            task_id=parent.task_id,
            task_digest=parent.digest,
            archive_digest=parent.archive_digest,
            evidence_digest=evidence.digest,
        )
        generation = Skill2EnvGeneration(
            job_id=job.job_id,
            source_id=source.source_id,
            owner_id=OWNER,
            idempotency_key=str(uuid4()),
            options=request.options.model_dump(mode="json"),
            stage="completed",
            candidates=[candidate.model_dump(mode="json")],
            completed_at=datetime.now(UTC),
        )
        session.add(generation)
        await session.flush()
        session.add(
            Skill2EnvTaskOrigin(
                task_id=parent.task_id,
                digest=parent.digest,
                generation_id=generation.generation_id,
                evidence_digest=evidence.digest,
                validated_at=datetime.now(UTC),
                security_approved_at=datetime.now(UTC),
            )
        )
        await session.flush()
    parent.state = ReviewState.ACCEPTED
    await session.flush()
    return parent


async def _fork(client, task_ids, **target):
    """Call the actual authenticated fork endpoint with selected parent identities."""
    response = await client.post(
        "/forks",
        headers=as_user(OWNER),
        json={"task_ids": [str(task_id) for task_id in task_ids], **target},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_mixed_accepted_parent_forks_keep_generated_lineage_draft(
    session,
    client,
    users,
    bundle_storage,
    tmp_path,
):
    """Generated drafts and ordinary accepted forks can join a private benchmark."""
    generated = await _accepted_parent(
        session, bundle_storage, tmp_path, "generated", generated=True
    )
    ordinary = await _accepted_parent(
        session, bundle_storage, tmp_path, "ordinary", generated=False
    )
    body = await _fork(
        client,
        [generated.task_id, ordinary.task_id],
        new_benchmark={
            "name": "Private fork set",
            "domain_keys": ["software_computing"],
            "capability_keys": ["coding_software_maintenance"],
        },
    )
    generated_fork, ordinary_fork = [
        await session.get(Task, UUID(entry["task_id"])) for entry in body["forks"]
    ]
    await session.refresh(generated_fork)
    await session.refresh(ordinary_fork)
    assert generated_fork.state is ReviewState.DRAFT
    assert ordinary_fork.state is ReviewState.ACCEPTED
    assert (
        generated_fork.visibility is ordinary_fork.visibility is TaskVisibility.PRIVATE
    )
    assert generated_fork.forked_from_digest == generated.digest
    assert ordinary_fork.forked_from_digest == ordinary.digest
    origin = await session.get(Skill2EnvTaskOrigin, generated_fork.task_id)
    parent_origin = await session.get(Skill2EnvTaskOrigin, generated.task_id)
    assert origin.generation_id == parent_origin.generation_id
    assert origin.source_task_id == generated.task_id
    assert origin.digest == generated_fork.digest != generated.digest
    assert origin.security_approved_at is None
    assert parent_origin.security_approved_at is not None
    assert await session.get(Skill2EnvTaskOrigin, ordinary_fork.task_id) is None
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask)
            .where(
                CustomBenchmarkTask.benchmark_id
                == UUID(body["benchmark"]["benchmark_id"]),
            )
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    assert [member.task_id for member in members] == [
        generated_fork.task_id,
        ordinary_fork.task_id,
    ]
    assert body["benchmark"]["visibility"] == "private"


@pytest.mark.parametrize("mutation", ["accepted", "public", "share"])
async def test_fresh_generated_fork_still_requires_its_own_approval(
    session,
    client,
    users,
    bundle_storage,
    tmp_path,
    mutation,
):
    """A generated fork refuses acceptance, public visibility and direct shares."""
    parent = await _accepted_parent(
        session, bundle_storage, tmp_path, "generated", generated=True
    )
    if mutation == "public":
        parent.provenance = TaskProvenance.BENCHMARK_REFERENCE
        await session.flush()
    body = await _fork(client, [parent.task_id])
    fork_id = UUID(body["forks"][0]["task_id"])
    with pytest.raises(
        DBAPIError, match="Skill2Env publication requires security approval"
    ):
        async with session.begin_nested():
            if mutation == "share":
                session.add(
                    TaskShare(task_id=fork_id, user_id="dev-reviewer", granted_by=OWNER)
                )
            else:
                values = (
                    {"visibility": TaskVisibility.BENCHMARK}
                    if mutation == "public"
                    else {"state": ReviewState.ACCEPTED}
                )
                await session.execute(
                    sa.update(Task).where(Task.task_id == fork_id).values(**values)
                )
            await session.flush()
    fork = await session.get(Task, fork_id)
    await session.refresh(fork)
    assert fork.state is ReviewState.DRAFT
    assert fork.visibility is TaskVisibility.PRIVATE
    assert (
        await session.get(Skill2EnvTaskOrigin, fork_id)
    ).security_approved_at is None
    assert await session.get(TaskShare, (fork_id, "dev-reviewer")) is None
