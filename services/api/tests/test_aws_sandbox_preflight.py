"""AWS admission checks real Harbor resource metadata and regional image readiness."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.db.tables import EnvironmentImage
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import resolve_aws_sandbox
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.aws_batch.models import AwsBatchSettings, RegionConfig, RegistrySettings
from ge_core.config import Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.review import ReviewState


def configured():
    image = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env@sha256:" + "a" * 64
    )
    region = RegionConfig(
        region="us-east-2",
        bucket="bucket",
        agent_queue="aq",
        grader_queue="gq",
        agent_template="at",
        grader_template="gt",
        agent_definition="ad",
        grader_definition="gd",
        agent_cluster="ac",
        grader_cluster="gc",
        subnets={"az": "subnet"},
        instance_types=["m6i.xlarge"],
        runner_image=image,
        egress_sidecar_image=image,
        registry_secret_arn="arn:aws:secretsmanager:us-east-2:304104589301:secret:ge/registry/awsbatch/us-east-2-test",
    )
    return Settings(
        awsbatch=AwsBatchSettings(
            enabled=True,
            account_id="304104589301",
            regions=[region],
            registry=RegistrySettings(
                audience="//iam.googleapis.com/projects/123/locations/global/workloadIdentityPools/test/providers/aws",
                puller_service_account="puller@project.iam.gserviceaccount.com",
            ),
        )
    )


async def task_bundle(tmp_path):
    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text("""schema_version = "1.4"
[task]
name = "test/aws"
version = "1.0.0"
description = "preflight fixture"
authors = []
keywords = []
[metadata]
[environment]
docker_image = "env:test"
[verifier]
environment_mode = "separate"
[verifier.environment]
docker_image = "verifier:test"
""")
    storage = LocalFileStorage(tmp_path / "cas")
    receipt = await storage.put_dir_layered(root)
    return storage, SimpleNamespace(
        archive_digest=receipt.digest,
        org="test",
        task_id=uuid4(),
        state=ReviewState.ACCEPTED,
    )


async def seed_images(session, size_bytes=0):
    for reference in ("env:test", "verifier:test"):
        session.add(
            EnvironmentImage(
                reference=reference,
                repository=f"us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/{reference.split(':')[0]}",
                tag="test",
                registry_host="us-east1-docker.pkg.dev",
                resolved_digest="sha256:" + "a" * 64,
                digest_source=ImageDigestSource.REGISTRY_DIGEST,
                image_origin=ImageOrigin.PLATFORM,
                size_bytes=size_bytes if reference == "env:test" else 0,
            )
        )
    await session.flush()


async def test_aws_preflight_freezes_task_resources_without_provider_calls(
    tmp_path, session
):
    await seed_images(session)
    storage, task = await task_bundle(tmp_path)
    settings = configured()
    environment, values = await resolve_aws_sandbox(
        settings=settings,
        storage=storage,
        task=task,
        bundle_root=tmp_path / "bundles",
        gateway=None,
        session=session,
    )
    assert environment == "awsbatch"
    assert values["resources"] == {
        "vcpus": 4,
        "memory_mib": 6144,
        "disk_gib": 100,
        "architecture": "x86_64",
    }
    assert values["images"] == {
        ref: "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/"
        + ref.split(":")[0]
        + "@sha256:"
        + "a" * 64
        for ref in ("env:test", "verifier:test")
    }


async def test_aws_preflight_refuses_unpublished_sidecar_before_materialising(tmp_path):
    settings = configured()
    settings.awsbatch.regions[0].egress_sidecar_image = ""
    with pytest.raises(JobSubmissionRefused, match="egress sidecar"):
        await resolve_aws_sandbox(
            settings=settings,
            storage=None,
            task=SimpleNamespace(
                archive_digest="sha256:" + "a" * 64,
                task_id=uuid4(),
                state=ReviewState.ACCEPTED,
            ),
            bundle_root=tmp_path / "bundles",
            gateway=None,
        )
    assert not (tmp_path / "bundles").exists()


async def test_aws_preflight_refuses_a_draft_task(tmp_path):
    """PR 248 round 7, thread PRRT_kwDOT8sw5c6gtNK2: an unpublished draft
    never satisfies "private until published AND reviewed" -- AWS Batch
    must refuse it before touching storage or provider APIs."""
    settings = configured()
    with pytest.raises(JobSubmissionRefused, match="accepted tasks only"):
        await resolve_aws_sandbox(
            settings=settings,
            storage=None,
            task=SimpleNamespace(
                archive_digest="sha256:" + "a" * 64,
                task_id=None,
                state=ReviewState.DRAFT,
            ),
            bundle_root=tmp_path / "bundles",
            gateway=None,
        )
    assert not (tmp_path / "bundles").exists()


async def test_aws_preflight_refuses_an_unreviewed_uploaded_bundle(tmp_path):
    """Codex (PR 248 round 8): POST /bundles yields a Task row in DRAFT review
    state, so a real task_id alone must not open the AWS lane."""
    settings = configured()
    with pytest.raises(JobSubmissionRefused, match="accepted tasks only"):
        await resolve_aws_sandbox(
            settings=settings,
            storage=None,
            task=SimpleNamespace(
                archive_digest="sha256:" + "a" * 64,
                task_id=uuid4(),
                state=ReviewState.DRAFT,
            ),
            bundle_root=tmp_path / "bundles",
            gateway=None,
        )
    assert not (tmp_path / "bundles").exists()


async def test_aws_disk_reservation_covers_recorded_image_bytes(tmp_path, session):
    """229d, PR 248 round eight follow-on: the disk reservation must cover the
    task's mirrored image bytes, recorded at ingest, not just scratch space."""
    storage, task = await task_bundle(tmp_path)
    settings = configured()
    settings.awsbatch.regions[0].disk_gib = 200
    await seed_images(session, 50 * 1024**3)
    environment, values = await resolve_aws_sandbox(
        settings=settings,
        storage=storage,
        task=task,
        bundle_root=tmp_path / "bundles",
        gateway=None,
        session=session,
    )
    assert environment == "awsbatch"
    assert values["resources"]["disk_gib"] == 120


async def test_aws_refuses_embedded_registry_digest_before_cloud_execution(tmp_path):
    storage, task = await task_bundle(tmp_path)
    root = tmp_path / "task"
    manifest = root / "task.toml"
    manifest.write_text(
        manifest.read_text().replace(
            "env:test", "us-docker.pkg.dev/project/images/env@sha256:" + "b" * 64
        )
    )
    task.archive_digest = (await storage.put_dir_layered(root)).digest
    with pytest.raises(JobSubmissionRefused, match="central registry"):
        await resolve_aws_sandbox(
            settings=configured(),
            storage=storage,
            task=task,
            bundle_root=tmp_path / "bundles",
            gateway=None,
        )


async def test_missing_catalog_image_refuses_without_a_provider_map(tmp_path, session):
    storage, task = await task_bundle(tmp_path)
    with pytest.raises(
        JobSubmissionRefused, match="no recorded central registry digest"
    ):
        await resolve_aws_sandbox(
            settings=configured(),
            storage=storage,
            task=task,
            bundle_root=tmp_path / "bundles",
            gateway=None,
            session=session,
        )


async def test_embedded_central_digest_is_frozen_without_remapping(tmp_path, session):
    await seed_images(session)
    storage, task = await task_bundle(tmp_path)
    root = tmp_path / "task"
    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env@sha256:" + "b" * 64
    )
    manifest = root / "task.toml"
    manifest.write_text(manifest.read_text().replace("env:test", pinned))
    task.archive_digest = (await storage.put_dir_layered(root)).digest
    _, values = await resolve_aws_sandbox(
        settings=configured(),
        storage=storage,
        task=task,
        bundle_root=tmp_path / "bundles",
        gateway=None,
        session=session,
    )
    assert values["images"][pinned] == pinned


@pytest.mark.parametrize("host_disk", [100, 200])
@pytest.mark.parametrize("recorded", [False, True])
async def test_source_bases_contribute_once_to_aws_disk_reservation(
    tmp_path, session, host_disk, recorded
):
    storage, task = await task_bundle(tmp_path)
    root = tmp_path / "task"
    with (root / "task.toml").open("a") as stream:
        stream.write('\n[metadata.ge]\nimage_policy="on_demand"\n')
    for role in ("environment", "tests"):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text("FROM large-base:1\n")
    task.archive_digest = (await storage.put_dir_layered(root)).digest
    settings = configured()
    settings.awsbatch.regions[0].disk_gib = host_disk
    session.add(
        EnvironmentImage(
            reference="large-base:1",
            repository=(
                "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/large-base"
                if recorded
                else "large-base"
            ),
            tag="1",
            registry_host="us-east1-docker.pkg.dev" if recorded else None,
            resolved_digest="sha256:" + "b" * 64 if recorded else None,
            digest_source=ImageDigestSource.REGISTRY_DIGEST if recorded else None,
            image_origin=ImageOrigin.PLATFORM,
            size_bytes=50 * 1024**3,
        )
    )
    await session.flush()
    call = resolve_aws_sandbox(
        settings=settings,
        storage=storage,
        task=task,
        bundle_root=tmp_path / "bundles",
        gateway=None,
        session=session,
    )
    if host_disk == 100:
        with pytest.raises(JobSubmissionRefused, match="disk host class"):
            await call
    else:
        environment, values = await call
        assert environment == "awsbatch"
        assert values["resources"]["disk_gib"] == 120
        if recorded:
            assert values["images"]["large-base:1"] == (
                "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/large-base"
                "@sha256:" + "b" * 64
            )
        else:
            assert "large-base:1" not in values["images"]
