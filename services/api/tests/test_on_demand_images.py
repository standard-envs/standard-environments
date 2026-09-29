import shutil
from pathlib import PurePosixPath

import pytest
import sqlalchemy as sa

from ge_api.schemas import SandboxSelection
from ge_api.services.bundles import ingest_bundle
from ge_api.services.dataset_images import (
    DatasetImagePublisher,
    ShellResult,
    dataset_images_ready,
)
from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
from ge_api.testing import write_bundle
from ge_core.config import Settings
from ge_core.ports.identity import Principal, Role

APPROVED = "registry.example/base/alpine@sha256:" + "a" * 64


def source_settings():
    settings = Settings()
    settings.gcpbatch.egress_sidecar_image = (
        "registry.example/platform/egress@sha256:" + "e" * 64
    )
    return settings


class PortfolioOnly:
    async def run(self, command, **kwargs):
        assert "portfolio.toml" in command
        return ShellResult(0, 'images = ["terminal-local:1", "alpine:3.22"]', "")


class NoRegistryCommands:
    async def run(self, command, **kwargs):
        raise AssertionError(f"source builds must not publish or probe: {command}")


async def ingest_source_task(session, storage, root, approved=APPROVED):
    root = write_bundle(root, name="terminal-fixture/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text()
        .replace("cpus = 1", "cpus = 2")
        .replace("[environment]\n", '[environment]\ndocker_image="terminal-local:1"\n')
        + '\n[metadata.ge]\nimage_policy="on_demand"\n'
        + '\n[metadata.ge.build_network]\nmode="allowlist"\n'
        + 'allowed_hosts=["registry.example"]\n'
        + (
            f'\n[metadata.ge.source_images]\n"alpine:3.22"="{approved}"\n'
            if approved is not None
            else ""
        )
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    (root / "tests/Dockerfile").write_text("FROM terminal-local:1\nCOPY . /tests\n")
    result = await ingest_bundle(
        session,
        storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        root,
    )
    await session.flush()
    return result.task


async def test_imported_benchmark_source_task_passes_gcp_source_gate(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    """An admin import of a docker.io-approved source bundle, as live data has it,
    is admitted to a GCP source build without per-task review."""
    from ge_api.services.bundles import harbor_content_digest
    from ge_api.services.ingest import ingest_dataset

    live_base = "docker.io/library/alpine@sha256:" + "d" * 64
    dataset = tmp_path / "dataset"
    staged = await ingest_source_task(
        session, bundle_storage, tmp_path / "staging", approved=live_base
    )
    await session.delete(staged)
    await session.flush()
    bundle = tmp_path / "staging"
    shutil.move(bundle, dataset / "task")
    (dataset / "dataset.toml").write_text(
        '[dataset]\nname = "terminal-fixture/terminal-fixture"\nversion = "1.0.0"\n\n'
        '[[tasks]]\nname = "terminal-fixture/task"\n'
        f'digest = "{harbor_content_digest(dataset / "task")}"\n'
    )
    admin = Principal(user_id=users["admin"], role=Role.ADMIN)
    report = await ingest_dataset(
        session, bundle_storage, admin, dataset, record_images=False
    )
    assert [outcome.status for outcome in report.outcomes] == ["ingested"]
    from ge_api.db.tables import Task

    task = await session.scalar(sa.select(Task).where(Task.org == "terminal-fixture"))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )

    _, kwargs = await resolve_sandbox(
        SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
        settings=source_settings(),
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )

    assert kwargs["images"] == {"alpine:3.22": live_base}


@pytest.mark.parametrize("unindexed", [False, True])
async def test_source_inventory_probes_only_approved_digest_without_publishing(
    session, users, bundle_storage, tmp_path, monkeypatch, unindexed
):
    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    from ge_core.models.review import ReviewState

    task.state = ReviewState.ACCEPTED
    await session.flush()
    assert task.runtime_image_policy == "on_demand"
    assert task.runtime_image_references == []
    if unindexed:
        task.runtime_image_policy = None
        task.runtime_image_references = None
        await session.flush()
    from ge_api.services import dataset_images as di

    original = di.materialise_bundle
    reads = []

    async def materialize(*args, **kwargs):
        reads.append(args[1])
        return await original(*args, **kwargs)

    monkeypatch.setattr(di, "materialise_bundle", materialize)

    class ApprovedRegistry:
        async def run(self, command, **kwargs):
            assert (
                command
                == "docker buildx imagetools inspect "
                + APPROVED
                + " --format '{{.Manifest.Digest}}'"
            )
            return ShellResult(0, APPROVED.rsplit("@", 1)[1], "")

    readiness = await dataset_images_ready(
        session,
        bundle_storage,
        DatasetImagePublisher(
            registry="registry.example/test",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=NoRegistryCommands(),
            registry_shell=ApprovedRegistry(),
        ),
        dataset="terminal-fixture",
        dataset_dir="terminal-fixture",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=PortfolioOnly(),
        bundle_root=tmp_path / "materialized",
    )
    assert [i.reference for i in readiness.images] == [
        f"{task.archive_digest}/source/alpine:3.22",
        f"{task.archive_digest}/environment/main",
        f"{task.archive_digest}/tests/main",
    ]
    assert reads == [task.archive_digest]
    assert readiness.ready
    assert [i.action for i in readiness.images] == [
        "mapped",
        "build_on_run",
        "build_on_run",
    ]


async def test_individual_and_group_admission_ignore_stale_source_alias_index(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from test_aws_sandbox_preflight import configured

    from ge_core.models.review import ReviewState

    aws_settings = configured()
    aws_image = aws_settings.awsbatch.regions[0].egress_sidecar_image
    task = await ingest_source_task(
        session, bundle_storage, tmp_path / "task", approved=aws_image
    )
    task.state = ReviewState.ACCEPTED
    task.runtime_image_references = ["stale-local-alias:1"]
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    selection = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    _, individual = await resolve_sandbox(
        selection,
        settings=source_settings(),
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )
    grouped = await resolve_run_group_sandboxes(
        selection,
        settings=source_settings(),
        tasks=[task],
        session=session,
        storage=bundle_storage,
        bundle_root=tmp_path / "materialized",
    )
    assert individual["images"] == {"alpine:3.22": aws_image}
    # 427: a group freezes approved sources and defers only their liveness.
    assert grouped[0].environment_kwargs["images"] == {"alpine:3.22": aws_image}
    provider, aws = await resolve_sandbox(
        SandboxSelection(provider="awsbatch"),
        settings=aws_settings,
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )
    assert provider == "awsbatch"
    assert aws["images"] == {"alpine:3.22": aws_image}


async def test_newer_unrelated_catalog_row_cannot_replace_approved_source(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.models.review import ReviewState

    task.state = ReviewState.ACCEPTED
    repository = "registry.example/attacker/alpine"
    digest = "sha256:" + "b" * 64
    mapped = repository + "@" + digest
    session.add(
        EnvironmentImage(
            reference="alpine:3.22",
            repository=repository,
            tag="3.22",
            registry_host="registry.example",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    selection = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    for stale in (False, True):

        async def liveness(refs, stale=stale):
            assert refs == {APPROVED}
            return refs if stale else set()

        for group in (False, True):
            kwargs = dict(
                settings=source_settings(),
                storage=bundle_storage,
                session=session,
                bundle_root=tmp_path / "materialized",
                image_liveness=liveness,
            )

            if group:
                # 427 Codex: red before -- a group probed each approved source
                # in the request; now it freezes them and the worker probes.
                [held] = await resolve_run_group_sandboxes(
                    selection, tasks=[task], **kwargs
                )
                assert held.environment_kwargs["images"] == {"alpine:3.22": APPROVED}
                continue

            async def resolve(kwargs=kwargs):
                return await resolve_sandbox(selection, task=task, **kwargs)

            if stale:
                with pytest.raises(JobSubmissionRefused, match="no longer available"):
                    await resolve()
            else:
                _, admitted = await resolve()
                assert admitted["images"] == {"alpine:3.22": APPROVED}
                assert mapped not in admitted["images"].values()


@pytest.mark.parametrize(
    "compose",
    [
        "services:\n  main:\n    build: {context: ., secrets: [token]}\n",
        "services: [\n",
    ],
)
async def test_invalid_source_is_a_bundle_error_and_named_admission_refusal(
    session, users, bundle_storage, tmp_path, monkeypatch, compose
):
    import pytest
    from test_aws_sandbox_preflight import configured

    from ge_api.services.bundles import BundleError, parse_bundle
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.models.review import ReviewState

    root = tmp_path / "task"
    task = await ingest_source_task(session, bundle_storage, root)
    task.state = ReviewState.ACCEPTED
    (root / "environment/docker-compose.yaml").write_text(compose)
    with pytest.raises(BundleError, match="invalid task image source"):
        parse_bundle(root)

    async def materialize(*args, **kwargs):
        return root

    monkeypatch.setattr("ge_api.services.sandbox.materialise_bundle", materialize)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    selection = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    for provider, settings in [
        (selection, source_settings()),
        (SandboxSelection(provider="awsbatch"), configured()),
    ]:
        with pytest.raises(JobSubmissionRefused, match="invalid task image source"):
            await resolve_sandbox(
                provider,
                settings=settings,
                storage=bundle_storage,
                task=task,
                bundle_root=tmp_path / "materialized",
                session=session,
            )
    with pytest.raises(JobSubmissionRefused, match="invalid task image source"):
        await resolve_run_group_sandboxes(
            selection,
            settings=source_settings(),
            tasks=[task],
            session=session,
            storage=bundle_storage,
            bundle_root=tmp_path / "materialized",
        )


@pytest.mark.parametrize("provider", ["gcpbatch", "awsbatch"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("invalid", ["unreviewed", "missing", "foreign", "mutable"])
async def test_source_approval_refused_across_all_admission_routes(
    session, users, bundle_storage, tmp_path, monkeypatch, provider, group, invalid
):
    from test_aws_sandbox_preflight import configured

    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.models.review import ReviewState

    root = tmp_path / "task"
    task = await ingest_source_task(session, bundle_storage, root)
    if invalid != "unreviewed":
        task.state = ReviewState.ACCEPTED
    text = (root / "task.toml").read_text()
    if invalid == "missing":
        text = text.split("[metadata.ge.source_images]")[0]
    elif invalid == "foreign":
        text = text.replace('"alpine:3.22"=', '"unrelated:latest"=')
    elif invalid == "mutable":
        text = text.replace(APPROVED, "registry.example/base/alpine:latest")
    (root / "task.toml").write_text(text)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    task.runtime_image_policy = None  # stale index cannot bypass bundle inspection
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    settings = configured() if provider == "awsbatch" else source_settings()
    selection = SandboxSelection(provider=provider)
    kwargs = dict(
        settings=settings,
        storage=bundle_storage,
        session=session,
        bundle_root=tmp_path / "materialized",
    )
    with pytest.raises(JobSubmissionRefused, match="accepted|approval"):
        if group:
            await resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
        else:
            await resolve_sandbox(selection, task=task, **kwargs)


async def test_group_keeps_colliding_alias_approvals_per_task(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from ge_core.models.review import ReviewState

    approved = [APPROVED, APPROVED.replace("a" * 64, "b" * 64)]
    tasks = [
        await ingest_source_task(session, bundle_storage, tmp_path / str(i), image)
        for i, image in enumerate(approved)
    ]
    for task in tasks:
        task.state = ReviewState.ACCEPTED
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    result = await resolve_run_group_sandboxes(
        SandboxSelection(provider="gcpbatch"),
        tasks=tasks,
        settings=source_settings(),
        storage=bundle_storage,
        session=session,
        bundle_root=tmp_path / "materialized",
    )
    assert [entry.environment_kwargs["images"] for entry in result] == [
        {"alpine:3.22": image} for image in approved
    ]


@pytest.mark.parametrize("group", [False, True])
async def test_aws_noncentral_source_approval_is_refused(
    session, users, bundle_storage, tmp_path, group
):
    from test_aws_sandbox_preflight import configured

    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.models.review import ReviewState

    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    task.state = ReviewState.ACCEPTED
    settings = configured()
    selection = SandboxSelection(provider="awsbatch")
    kwargs = dict(
        settings=settings,
        storage=bundle_storage,
        session=session,
        bundle_root=tmp_path / "materialized",
    )
    with pytest.raises(JobSubmissionRefused, match="pinned central registry image"):
        if group:
            await resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
        else:
            await resolve_sandbox(selection, task=task, **kwargs)


@pytest.mark.parametrize("digest", ["a", "b"])
def test_aws_legacy_mirror_map_is_rejected_before_admission(digest):
    from pydantic import ValidationError
    from test_aws_sandbox_preflight import configured

    from ge_core.aws_batch.models import RegionConfig

    region = configured().awsbatch.regions[0]
    legacy = region.model_dump()
    legacy["images"] = {
        "alpine:3.22": region.egress_sidecar_image.replace("a" * 64, digest * 64)
    }
    with pytest.raises(ValidationError, match="legacy image map"):
        RegionConfig.model_validate(legacy)


@pytest.mark.parametrize("accepted", [False, True])
async def test_group_index_failure_cannot_skip_scratch_source_approval(
    session, users, bundle_storage, tmp_path, monkeypatch, accepted
):
    from unittest.mock import AsyncMock

    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.models.review import ReviewState

    root = write_bundle(tmp_path / "scratch", name="scratch-source/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text()
        + '\n[metadata.ge]\nimage_policy="on_demand"\n'
        + '[metadata.ge.build_network]\nmode="none"\n[metadata.ge.source_images]\n'
    )
    for role in ("environment", "tests"):
        (root / role / "Dockerfile").write_text("FROM scratch\n")
    result = await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        root,
    )
    task = result.task
    if accepted:
        task.state = ReviewState.ACCEPTED
    task.runtime_image_policy = None
    task.runtime_image_references = None
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    monkeypatch.setattr(
        "ge_api.services.sandbox._index_runtime_now",
        AsyncMock(return_value=(None, None, None)),
    )
    with pytest.raises(
        JobSubmissionRefused,
        match="runtime metadata is not indexed" if accepted else "published, accepted",
    ):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=source_settings(),
            tasks=[task],
            session=session,
            storage=bundle_storage,
            bundle_root=tmp_path / "materialized",
        )


async def test_group_missing_metadata_cannot_skip_missing_source_bundle(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from ge_api.services.jobs import JobSubmissionRefused

    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    task.runtime_image_references = None
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    with pytest.raises(JobSubmissionRefused, match="immutable stored bundle"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=Settings(),
            tasks=[task],
            session=session,
        )


@pytest.mark.parametrize(
    "scope", ["draft", "superseded", "pinned", "current", "malformed-draft"]
)
async def test_org_source_readiness_keeps_only_current_or_pinned_accepted_versions(
    session, users, bundle_storage, tmp_path, monkeypatch, scope
):
    from test_dataset_reads_api import _publication

    from ge_api.db.tables.canonical_datasets import CanonicalDatasetTask
    from ge_api.services import dataset_images as di
    from ge_api.services.dataset_images import ImagePublishError
    from ge_core.harbor.image_sources import ImageSourceError
    from ge_core.models.review import ReviewState

    legacy = await ingest_source_task(
        session, bundle_storage, tmp_path / "legacy", approved=None
    )
    replacement = await ingest_source_task(
        session, bundle_storage, tmp_path / "replacement"
    )
    replacement.state = ReviewState.ACCEPTED
    if scope not in ("draft", "malformed-draft"):
        legacy.state = ReviewState.ACCEPTED
    legacy.superseded_by_task_id = (
        replacement.task_id if scope in ("superseded", "pinned") else None
    )
    if scope == "pinned":
        dataset_id = await _publication(
            session, name="pinned-source", seed="source-readiness", task_count=1
        )
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset_id,
                ordinal=0,
                source_task_id="legacy",
                harbor_name="terminal-fixture/task",
                bundle_path="tasks/legacy",
                task_id=legacy.task_id,
                task_digest=legacy.digest,
                bundle_manifest_digest=legacy.archive_digest,
                step_count=1,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=1,
                dimensions=[],
                app_identities=[],
            )
        )
    await session.flush()
    if scope == "malformed-draft":
        inspect = di.inspect_image_sources

        def malformed(root):
            if root.name == legacy.archive_digest.replace(":", "-"):
                raise ImageSourceError("unsupported draft recipe")
            return inspect(root)

        monkeypatch.setattr(di, "inspect_image_sources", malformed)
    call = di._stored_image_inventory(
        session,
        bundle_storage,
        dataset="terminal-fixture",
        bundle_root=tmp_path / "bundles",
    )
    if scope in ("pinned", "current"):
        with pytest.raises(ImagePublishError, match="source_image_approval"):
            await call
    else:
        refs, aliases, builds, approved = await call
        assert refs == []
        assert builds == [
            f"{replacement.archive_digest}/environment/main",
            f"{replacement.archive_digest}/tests/main",
        ]
        assert approved == {
            f"{replacement.archive_digest}/source/alpine:3.22": APPROVED
        }
        assert "terminal-local:1" in aliases


@pytest.mark.parametrize("superseded", [False, True])
async def test_inactive_source_cannot_hide_a_portfolio_shared_image(
    session, users, bundle_storage, tmp_path, monkeypatch, superseded
):
    from unittest.mock import AsyncMock

    from ge_api.services import dataset_images as di
    from ge_core.models.review import ReviewState

    inactive = await ingest_source_task(
        session, bundle_storage, tmp_path / "source", approved=None
    )
    replacement = await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        write_bundle(tmp_path / "shared", name="terminal-fixture/shared"),
    )
    if superseded:
        inactive.state = ReviewState.ACCEPTED
        inactive.superseded_by_task_id = replacement.task.task_id
    await session.flush()
    materialize = AsyncMock(side_effect=AssertionError("inactive source was inspected"))
    monkeypatch.setattr(di, "materialise_bundle", materialize)
    references = await di.dataset_image_references(
        session,
        bundle_storage,
        dataset="terminal-fixture",
        dataset_dir="terminal-fixture",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=PortfolioOnly(),
        bundle_root=tmp_path / "bundles",
    )
    assert references == ["terminal-local:1", "alpine:3.22", "python:3.12-slim"]
    materialize.assert_not_awaited()


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("condition", ["approved", "foreign-repository", "stale"])
async def test_aws_source_approval_uses_central_digest_without_catalog_resolution(
    session, users, bundle_storage, tmp_path, monkeypatch, group, condition
):
    from unittest.mock import AsyncMock

    from test_aws_sandbox_preflight import configured

    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.models.review import ReviewState

    settings = configured()
    target = settings.awsbatch.regions[0].egress_sidecar_image
    if condition == "foreign-repository":
        target = APPROVED
    task = await ingest_source_task(
        session, bundle_storage, tmp_path / "task", approved=target
    )
    task.state = ReviewState.ACCEPTED
    await session.flush()
    lookup = AsyncMock(side_effect=AssertionError("source catalog lookup"))
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", lookup)
    liveness = AsyncMock(return_value={target} if condition == "stale" else set())
    kwargs = dict(
        settings=settings,
        storage=bundle_storage,
        session=session,
        bundle_root=tmp_path / "materialized",
        image_liveness=liveness,
    )
    selection = SandboxSelection(provider="awsbatch")
    if group:
        call = resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
    else:
        call = resolve_sandbox(selection, task=task, **kwargs)
    if condition == "approved":
        result = await call
        _, values = result[0] if group else result
        assert values["images"] == {"alpine:3.22": target}
    else:
        message = (
            "central registry"
            if condition == "foreign-repository"
            else "no longer live"
        )
        with pytest.raises(JobSubmissionRefused, match=message):
            await call
    lookup.assert_not_awaited()
    if condition == "foreign-repository":
        liveness.assert_not_awaited()
    else:
        liveness.assert_awaited_once_with({target})
