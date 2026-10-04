"""Runtime receipts grant local Docker execution without widening hosted admission."""

import shutil
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_skill2env_portfolio import generated_task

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
from ge_core.config import Ec2Settings, GcpBatchSettings, Settings, StorageSettings
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role

PINNED = "docker.io/library/alpine@sha256:" + "b" * 64


@pytest.fixture
async def admission_case(isolated_engine, tmp_path):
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
        ec2=Ec2Settings(
            security_group_id="sg-0123456789abcdef0",
            role_arn="arn:aws:iam::076463784618:role/ge-ec2-worker",
            web_identity_audience="104729000000000000001",
            registry_puller="puller@test-project.iam.gserviceaccount.com",
        ),
    )
    return SimpleNamespace(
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
async def test_private_runtime_receipt_cannot_admit_gcp_sources(admission_case, group):
    """A valid private receipt refuses hosted source builds before external work."""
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
        with pytest.raises(
            JobSubmissionRefused, match="published, accepted task version"
        ):
            await resolve(case, session, task, group, "gcpbatch", publisher, liveness)
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == before
        )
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
    assert resolved == ("docker", {"source_build_images": {"alpine:3": PINNED}})
    publisher.assert_not_awaited()
    liveness.assert_not_awaited()


@pytest.mark.parametrize("group", [False, True])
async def test_private_runtime_receipt_keeps_ec2_source_refusal(admission_case, group):
    """The existing EC2 source-build refusal also survives the Docker exception."""
    case = admission_case
    publisher, liveness = AsyncMock(), AsyncMock(return_value=set())
    async with case.factory() as session:
        task = await session.get(Task, case.task_id)
        with pytest.raises(JobSubmissionRefused, match="source-built task image"):
            await resolve(case, session, task, group, "ec2", publisher, liveness)
    publisher.assert_not_awaited()
    liveness.assert_not_awaited()
