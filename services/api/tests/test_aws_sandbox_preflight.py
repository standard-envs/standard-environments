"""AWS admission checks real Harbor resource metadata and regional image readiness."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import EnvironmentImage, Task, TaskEnvironmentImage, User
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import resolve_aws_sandbox
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.aws_batch.models import AwsBatchSettings, RegionConfig, RegistrySettings
from ge_core.config import Settings
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Role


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


async def seed_images(session, size_bytes=0, *, task=None):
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
    if task is not None:
        await bind_images(session, task)


async def bind_images(session, task, *, unbound=False):
    owner = User(
        user_id=str(task.task_id), role=Role.CONTRIBUTOR, display_name="Image owner"
    )
    session.add(owner)
    await session.flush()
    session.add(
        Task(
            task_id=task.task_id,
            org=task.org,
            name=str(task.task_id),
            digest="sha256:" + task.task_id.hex * 2,
            archive_digest=task.archive_digest,
            state=task.state,
            contributor_id=owner.user_id,
            title="Registry fixture",
        )
    )
    await session.flush()
    rows = [] if unbound else await session.scalars(sa.select(EnvironmentImage))
    for row in rows:
        session.add(
            TaskEnvironmentImage(
                task_id=task.task_id,
                image_id=row.image_id,
                role="verifier" if row.reference == "verifier:test" else "agent",
            )
        )
    await session.flush()


async def test_aws_preflight_freezes_task_resources_without_provider_calls(
    tmp_path, session
):
    storage, task = await task_bundle(tmp_path)
    await seed_images(session, task=task)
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
    await seed_images(session, 50 * 1024**3, task=task)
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
    storage, task = await task_bundle(tmp_path)
    await seed_images(session, task=task)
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
        stream.write(
            '\n[metadata.ge]\nimage_policy="on_demand"\n[metadata.ge.build_network]\nmode="none"\n'
        )
        stream.write(
            '\n[metadata.ge.source_images]\n"large-base:1"="registry.example/base@sha256:'
            + "a" * 64
            + '"\n'
        )
    for role in ("environment", "tests"):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text("FROM large-base:1\n")
    task.archive_digest = (await storage.put_dir_layered(root)).digest
    settings = configured()
    settings.awsbatch.regions[0].disk_gib = host_disk
    settings.awsbatch.regions[0].images["large-base:1"] = settings.awsbatch.regions[
        0
    ].egress_sidecar_image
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
    await bind_images(session, task)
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
        assert values["images"]["large-base:1"] == (
            settings.awsbatch.regions[0].egress_sidecar_image
        )


async def test_unfederated_region_refuses_before_bundle_materialisation(tmp_path):
    settings = configured()
    other = settings.awsbatch.regions[0].model_copy(update={"region": "us-west-2"})
    settings.awsbatch.regions.append(other)
    with pytest.raises(JobSubmissionRefused, match="us-west-2.*registry federation"):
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
    other.enabled = False
    assert settings.awsbatch.missing() == []
    other.enabled = True
    settings.awsbatch.registry.authorized_regions.append(other.region)
    assert settings.awsbatch.missing() == []


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("embedded", [False, True])
async def test_deleted_registry_image_refuses_single_and_group_submissions(
    tmp_path, session, grouped, embedded
):
    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox

    storage, task = await task_bundle(tmp_path)
    await seed_images(session, task=task)
    dead = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env@sha256:" + "a" * 64
    if embedded:
        manifest = tmp_path / "task" / "task.toml"
        manifest.write_text(manifest.read_text().replace("env:test", dead))
        task.archive_digest = (await storage.put_dir_layered(manifest.parent)).digest
    probes = []

    async def liveness(references):
        probes.append(references)
        return {dead}

    kwargs = dict(
        settings=configured(),
        storage=storage,
        bundle_root=tmp_path / "bundles",
        session=session,
        image_liveness=liveness,
    )
    selection = SandboxSelection(provider="awsbatch")
    with pytest.raises(JobSubmissionRefused, match="no longer live"):
        if grouped:
            await resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
        else:
            await resolve_sandbox(selection, task=task, **kwargs)
    assert probes == [{dead, dead.replace("/env@", "/verifier@")}]


@pytest.mark.parametrize("bound", [False, True])
async def test_another_tasks_alias_cannot_replace_accepted_image(
    tmp_path, session, bound
):
    from datetime import UTC, datetime, timedelta

    storage, task = await task_bundle(tmp_path)
    await seed_images(session, task=task if bound else None)
    if not bound:
        await bind_images(session, task, unbound=True)
    session.add(
        EnvironmentImage(
            reference="env:test",
            repository="us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/unrelated",
            tag="test",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "c" * 64,
            resolved_at=datetime.now(UTC) + timedelta(days=1),
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    call = resolve_aws_sandbox(
        settings=configured(),
        storage=storage,
        task=task,
        bundle_root=tmp_path / "bundles",
        gateway=None,
        session=session,
    )
    if bound:
        _, values = await call
        assert values["images"]["env:test"] == (
            "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env@sha256:"
            + "a" * 64
        )
    else:
        with pytest.raises(JobSubmissionRefused, match="task version"):
            await call


async def test_conflicting_task_image_bindings_refuse_instead_of_choosing_latest(
    tmp_path, session
):
    storage, task = await task_bundle(tmp_path)
    await seed_images(session, task=task)
    image = EnvironmentImage(
        reference="env:test",
        repository="us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env",
        tag="test",
        registry_host="us-east1-docker.pkg.dev",
        resolved_digest="sha256:" + "d" * 64,
        digest_source=ImageDigestSource.REGISTRY_DIGEST,
        image_origin=ImageOrigin.PLATFORM,
    )
    session.add(image)
    await session.flush()
    session.add(
        TaskEnvironmentImage(
            task_id=task.task_id, image_id=image.image_id, role="agent"
        )
    )
    await session.flush()
    with pytest.raises(JobSubmissionRefused, match="task version"):
        await resolve_aws_sandbox(
            settings=configured(),
            storage=storage,
            task=task,
            bundle_root=tmp_path / "bundles",
            gateway=None,
            session=session,
        )


async def test_pinned_central_source_base_is_staged_without_a_catalog_row(
    tmp_path, session
):
    storage, task = await task_bundle(tmp_path)
    root = tmp_path / "task"
    pinned = (
        "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/base@sha256:" + "b" * 64
    )
    with (root / "task.toml").open("a") as stream:
        stream.write('\n[metadata.ge]\nimage_policy="on_demand"\n')
        stream.write(f'\n[metadata.ge.source_images]\n"{pinned}"="{pinned}"\n')
        stream.write('\n[metadata.ge.build_network]\nmode="none"\n')
    for role in ("environment", "tests"):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text(f"FROM {pinned}\n")
    task.archive_digest = (await storage.put_dir_layered(root)).digest
    _, values = await resolve_aws_sandbox(
        settings=configured(),
        storage=storage,
        task=task,
        bundle_root=tmp_path / "bundles",
        gateway=None,
        session=session,
    )
    assert values["images"] == {pinned: pinned}


@pytest.mark.parametrize("source_built", [False, True])
@pytest.mark.parametrize("prefix", ["", "docker.io/library/"])
async def test_task_sidecar_alias_collision_refuses_before_catalog_lookup(
    tmp_path, prefix, source_built
):
    from ge_core.gcp_batch.egress import sidecar_local_name

    storage, task = await task_bundle(tmp_path)
    manifest = tmp_path / "task" / "task.toml"
    alias = prefix + sidecar_local_name()
    manifest.write_text(manifest.read_text().replace("env:test", alias))
    if source_built:
        with manifest.open("a") as stream:
            stream.write('\n[metadata.ge]\nimage_policy="on_demand"\n')
        for role in ("environment", "tests"):
            (manifest.parent / role).mkdir()
            (manifest.parent / role / "Dockerfile").write_text("FROM python:3.12\n")
    task.archive_digest = (await storage.put_dir_layered(manifest.parent)).digest
    with pytest.raises(JobSubmissionRefused, match="reserved platform image"):
        await resolve_aws_sandbox(
            settings=configured(),
            storage=storage,
            task=task,
            bundle_root=tmp_path / "bundles",
            gateway=None,
        )


@pytest.mark.parametrize("host_disk", [100, 200])
async def test_disk_size_uses_older_task_bound_digest(tmp_path, session, host_disk):
    from datetime import UTC, datetime

    storage, task = await task_bundle(tmp_path)
    await seed_images(session, 50 * 1024**3, task=task)
    session.add(
        EnvironmentImage(
            reference="env:test",
            repository="us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/env",
            tag="newer",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "b" * 64,
            resolved_at=datetime.now(UTC),
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
            size_bytes=1024,
        )
    )
    await session.flush()
    settings = configured()
    settings.awsbatch.regions[0].disk_gib = host_disk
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
        _, values = await call
        assert values["resources"]["disk_gib"] == 120
        assert values["images"]["env:test"].endswith("a" * 64)


@pytest.mark.parametrize("kind", ["compose", "source"])
@pytest.mark.parametrize("host_disk", [100, 200])
async def test_unbound_pinned_ancillary_image_sizes_disk(
    tmp_path, session, monkeypatch, kind, host_disk
):
    from datetime import UTC, datetime

    storage, task = await task_bundle(tmp_path)
    await seed_images(session, task=task)
    root = tmp_path / "task"
    repository = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/large"
    digest = "sha256:" + "c" * 64
    pinned = f"{repository}@{digest}"
    (root / "environment").mkdir()
    if kind == "compose":
        (root / "environment/docker-compose.yaml").write_text(
            f"services:\n  sidecar:\n    image: {pinned}\n"
            "    cpus: 0.1\n    mem_limit: 1m\n"
        )
    else:
        (root / "environment/Dockerfile").write_text(f"FROM {pinned}\n")
        with (root / "task.toml").open("a") as stream:
            stream.write(
                '\n[metadata.ge]\nimage_policy="on_demand"\n'
                '[metadata.ge.build_network]\nmode="none"\n'
                f'\n[metadata.ge.source_images]\n"{pinned}"="{pinned}"\n'
                '"verifier:test"="'
                + configured().awsbatch.regions[0].egress_sidecar_image
                + '"\n'
            )
    task.archive_digest = (await storage.put_dir_layered(root)).digest
    from ge_api.services.images import resolve_image

    monkeypatch.setattr("ge_api.services.images.shutil.which", lambda _: "/docker")

    async def inspect(argv, timeout):
        assert argv[3] == pinned
        return 0, f"mirror.example/copy@sha256:{'d' * 64}|sha256:id|{50 * 1024**3}", ""

    resolved = await resolve_image(pinned, runner=inspect)
    assert resolved.resolved_digest != digest
    for reference, row_digest, size in (
        (resolved.reference, resolved.resolved_digest, resolved.size_bytes),
        ("large:alias", digest, 1024),
        ("large:stale", "sha256:" + "e" * 64, 1000 * 1024**3),
    ):
        session.add(
            EnvironmentImage(
                reference=reference,
                repository=repository,
                tag=None,
                registry_host="us-east1-docker.pkg.dev",
                resolved_digest=row_digest,
                resolved_at=datetime.now(UTC),
                digest_source=ImageDigestSource.REGISTRY_DIGEST,
                image_origin=ImageOrigin.PLATFORM,
                size_bytes=size,
            )
        )
    await session.flush()
    settings = configured()
    settings.awsbatch.regions[0].disk_gib = host_disk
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
        _, values = await call
        assert values["resources"]["disk_gib"] == 120
        assert values["images"][pinned] == pinned
