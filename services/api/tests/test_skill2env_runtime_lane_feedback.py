"""Exact runtime receipts admit private source tasks through normal execution lanes."""

import shutil
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from skill2env_support import generated_task
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import JobSubmission, Task, User
from ge_api.db.tables.skill2env import Skill2EnvTaskOrigin
from ge_api.schemas import SandboxSelection
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import (
    SandboxPreflightPending,
    resolve_run_group_sandboxes,
    resolve_sandbox,
)
from ge_api.testing import write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import GcpBatchSettings, Settings, StorageSettings
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role

PINNED = "docker.io/library/alpine@sha256:" + "b" * 64


@pytest.fixture
async def admission_case(isolated_engine, tmp_path, monkeypatch):
    """Persist exact generated lineage and a real source-build bundle in local CAS."""
    storage = LocalFileStorage(tmp_path / "cas")
    root = write_bundle(tmp_path / "bundle", name="skill2env-test/stored-source")
    for role in ("environment", "tests"):
        (root / role).mkdir(exist_ok=True)
        (root / role / "Dockerfile").write_text("FROM alpine:3\n")
    with (root / "task.toml").open("a") as document:
        document.write(
            '\n[metadata.ge]\nimage_policy="on_demand"\n'
            '[metadata.ge.build_network]\nmode="none"\n'
            f'[metadata.ge.source_images]\n"alpine:3"="{PINNED}"\n'
        )
    archive = await storage.put_dir_layered(root)
    accepted_root = shutil.copytree(root, tmp_path / "accepted-bundle")
    accepted_toml = accepted_root / "task.toml"
    accepted_toml.write_text(
        accepted_toml.read_text().replace(
            "skill2env-test/stored-source", "reviewed-test/stored-source"
        )
    )
    accepted_archive = await storage.put_dir_layered(accepted_root)
    evidence = await storage.put_bytes(
        b'{"generation": "passed", "validation": "passed"}'
    )
    digest = harbor_content_digest(root)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await session.flush()
        lineage = await generated_task(session, None)
        parent_origin = await session.get(Skill2EnvTaskOrigin, lineage.task_id)
        task = Task(
            org="skill2env-test",
            name="stored-source",
            version=1,
            digest=digest,
            archive_digest=archive.digest,
            title="Stored source",
            contributor_id="dev-contributor",
            state=ReviewState.DRAFT,
            visibility=TaskVisibility.PRIVATE,
            generated_origin="unapproved",
        )
        accepted = Task(
            org="reviewed-test",
            name="stored-source",
            version=1,
            digest=harbor_content_digest(accepted_root),
            archive_digest=accepted_archive.digest,
            title="Reviewed source",
            contributor_id="dev-contributor",
            state=ReviewState.ACCEPTED,
        )
        session.add_all([task, accepted])
        await session.flush()
        session.add(
            Skill2EnvTaskOrigin(
                task_id=task.task_id,
                digest=digest,
                generation_id=parent_origin.generation_id,
                evidence_digest=evidence.digest,
                validated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    settings = Settings(
        _env_file=None,
        storage=StorageSettings(
            backend="gcs",
            bucket="test-task-cas",
            project="test-project",
            signing_service_account="signer@test-project.iam.gserviceaccount.com",
        ),
        gcpbatch=GcpBatchSettings(
            project="test-project",
            region="us-central1",
            bucket="test-output",
            runner_service_account="runner@test-project.iam.gserviceaccount.com",
            worker_service_account="worker@test-project.iam.gserviceaccount.com",
            runner_image="us-central1-docker.pkg.dev/test-project/ge/runner:tested",
            egress_sidecar_image="us-central1-docker.pkg.dev/test-project/ge/egress:tested",
        ),
    )
    helper_pin = (
        settings.gcpbatch.egress_sidecar_image.split(":")[0] + "@sha256:" + "e" * 64
    )
    monkeypatch.setattr(
        "google.auth.default", lambda **kwargs: (object(), "test-project")
    )
    monkeypatch.setattr(
        "ge_core.gcp_batch.registry.RegistryImageResolver",
        lambda **kwargs: SimpleNamespace(digest_for=AsyncMock(return_value=helper_pin)),
    )
    return SimpleNamespace(
        helper_pin=helper_pin,
        factory=factory,
        storage=storage,
        settings=settings,
        task_id=task.task_id,
        accepted_id=accepted.task_id,
    )


async def resolve(case, session, task, group, provider, publisher, liveness):
    """Exercise direct and group admission with mocked external collaborators."""
    arguments = dict(
        settings=case.settings,
        storage=case.storage,
        session=session,
        image_publisher=publisher,
        image_liveness=liveness,
    )
    selection = SandboxSelection(provider=provider)
    if group:
        return (
            await resolve_run_group_sandboxes(selection, tasks=[task], **arguments)
        )[0]
    return await resolve_sandbox(selection, task=task, **arguments)


@pytest.mark.parametrize("group", [False, True])
async def test_private_runtime_receipt_admits_gcp_sources(admission_case, group):
    """A validated private draft uses the normal pinned-base cloud build path."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
        assert (
            task.state == ReviewState.DRAFT
            and task.visibility == TaskVisibility.PRIVATE
        )
        assert origin.digest == task.digest and origin.validated_at is not None
        assert (
            origin.evidence_digest is not None and origin.security_approved_at is None
        )
        before = await session.scalar(
            sa.select(sa.func.count()).select_from(JobSubmission)
        )
        resolved = await resolve(
            case, session, task, group, "gcpbatch", publisher, liveness
        )
        expected = {
            "project_id": "test-project",
            "region": "us-central1",
            "images": {"alpine:3": PINNED},
        }
        if group:
            assert isinstance(resolved, SandboxPreflightPending)
            assert resolved.environment_kwargs == expected
            liveness.assert_not_awaited()
        else:
            assert resolved == ("gcpbatch", expected)
            liveness.assert_awaited_once_with({PINNED})
        assert task.state == ReviewState.DRAFT
        assert task.visibility == TaskVisibility.PRIVATE
        assert origin.security_approved_at is None
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == before
        )
    publisher.assert_not_awaited()


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("invalid", ["missing_receipt", "missing_evidence"])
async def test_invalid_generated_receipt_refuses_before_external_work(
    admission_case, provider, group, invalid
):
    """Neither lane admits an incompletely validated generated version."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
        if invalid == "missing_receipt":
            origin.validated_at = None
        else:
            origin.evidence_digest = None
        await session.flush()
        with pytest.raises(JobSubmissionRefused, match="no valid Skill2Env receipt"):
            await resolve(case, session, task, group, provider, publisher, liveness)
    publisher.assert_not_awaited()
    liveness.assert_not_awaited()


@pytest.mark.parametrize("group", [False, True])
async def test_accepted_source_task_keeps_gcp_admission(admission_case, group):
    """Published accepted source bundles keep their existing hosted admission path."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.accepted_id)
        resolved = await resolve(
            case, session, task, group, "gcpbatch", publisher, liveness
        )
    expected = {
        "project_id": "test-project",
        "region": "us-central1",
        "images": {"alpine:3": PINNED},
    }
    if group:
        assert isinstance(resolved, SandboxPreflightPending)
        assert resolved.environment_kwargs == expected
        liveness.assert_not_awaited()
    else:
        assert resolved == ("gcpbatch", expected)
        liveness.assert_awaited_once_with({PINNED})
    publisher.assert_not_awaited()


@pytest.mark.parametrize("group", [False, True])
async def test_private_runtime_receipt_keeps_docker_admission(admission_case, group):
    """Exact private receipts still admit the Docker source builder and pinned bases."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        resolved = await resolve(
            case, session, task, group, "docker", publisher, liveness
        )
    from ge_core.gcp_batch.egress import sidecar_local_name

    assert resolved == (
        "docker",
        {
            "source_build_images": {"alpine:3": PINNED},
            "images": {sidecar_local_name(): case.helper_pin},
        },
    )
    publisher.assert_not_awaited()
    liveness.assert_not_awaited()


async def use_creation_receipt(case, session, task, **changes):
    """Point the task's origin at an unvalidated creation receipt bound to it, with
    *changes* applied to the receipt, and return the origin."""
    import json

    from ge_api.db.tables.skill2env import Skill2EnvGeneration

    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    generation = await session.get(Skill2EnvGeneration, origin.generation_id)
    evidence = {
        "job_id": str(generation.job_id),
        "variant": 0,
        "task_digest": task.digest,
        "archive_digest": task.archive_digest,
        "schema_valid": True,
        "creation_checks_passed": True,
        "runtime_validated": False,
        "quality_check_passed": False,
        **changes,
    }
    receipt = await case.storage.put_bytes(json.dumps(evidence).encode())
    origin.evidence_digest = receipt.digest
    origin.validated_at = None
    await session.flush()
    return origin


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("group", [False, True])
async def test_private_creation_can_request_first_trial(
    admission_case, provider, group
):
    """An exact creation receipt permits a first trial without preexisting rewards."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        origin = await use_creation_receipt(case, session, task)
        resolved = await resolve(
            case, session, task, group, provider, publisher, liveness
        )
        if provider == "gcpbatch" and group:
            assert isinstance(resolved, SandboxPreflightPending)
            assert resolved.environment_kwargs["images"] == {"alpine:3": PINNED}
        else:
            assert resolved[0] == provider
            key = "source_build_images" if provider == "docker" else "images"
            assert resolved[1][key] == {"alpine:3": PINNED}
        assert origin.validated_at is None and origin.security_approved_at is None
        assert task.state == ReviewState.DRAFT
    publisher.assert_not_awaited()


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize(
    "changes",
    [
        {"job_id": "00000000-0000-0000-0000-000000000000"},
        {"task_digest": "sha256:" + "0" * 64},
        {"archive_digest": "sha256:" + "0" * 64},
        {"schema_valid": False},
        {"creation_checks_passed": False},
        {"runtime_validated": True},
        {"quality_check_passed": True},
        {"harbor": {"trials": []}},
        {"oracle_reward": 1.0},
        {"nop_reward": 0.0},
    ],
    ids=lambda changes: next(iter(changes)),
)
async def test_mismatched_creation_receipt_refuses_first_trial(
    admission_case, provider, group, changes
):
    """A creation receipt bound to another job, task or archive, or carrying trial
    results, admits no first trial on either lane."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        await use_creation_receipt(case, session, task, **changes)
        with pytest.raises(JobSubmissionRefused, match="no valid Skill2Env receipt"):
            await resolve(case, session, task, group, provider, publisher, liveness)
    publisher.assert_not_awaited()
    liveness.assert_not_awaited()


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("receipt", ["malformed", "missing"])
async def test_unreadable_creation_receipt_refuses_first_trial(
    admission_case, provider, group, receipt
):
    """A creation receipt that is not JSON, or is absent from CAS, is refused before
    any launch work instead of failing the request."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        origin = await use_creation_receipt(case, session, task)
        if receipt == "malformed":
            origin.evidence_digest = (await case.storage.put_bytes(b"{")).digest
        else:
            origin.evidence_digest = "sha256:" + "e" * 64
        await session.flush()
        with pytest.raises(JobSubmissionRefused, match="no valid Skill2Env receipt"):
            await resolve(case, session, task, group, provider, publisher, liveness)
    publisher.assert_not_awaited()
    liveness.assert_not_awaited()
