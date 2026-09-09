from pathlib import PurePosixPath

import pytest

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


class PortfolioOnly:
    async def run(self, command, **kwargs):
        assert "portfolio.toml" in command
        return ShellResult(0, 'images = ["terminal-local:1"]', "")


class NoRegistryCommands:
    async def run(self, command, **kwargs):
        raise AssertionError(f"source builds must not publish or probe: {command}")


async def ingest_source_task(session, storage, root):
    root = write_bundle(root, name="terminal-fixture/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text()
        .replace("cpus = 1", "cpus = 2")
        .replace("[environment]\n", '[environment]\ndocker_image="terminal-local:1"\n')
        + '\n[metadata.ge]\nimage_policy="on_demand"\n'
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


@pytest.mark.parametrize("unindexed", [False, True])
async def test_publishing_source_inventory_never_pushes_or_probes_images(
    session, users, bundle_storage, tmp_path, monkeypatch, unindexed
):
    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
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
    readiness = await dataset_images_ready(
        session,
        bundle_storage,
        DatasetImagePublisher(
            registry="registry.example/test",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=NoRegistryCommands(),
            registry_shell=NoRegistryCommands(),
        ),
        dataset="terminal-fixture",
        dataset_dir="terminal-fixture",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=PortfolioOnly(),
        bundle_root=tmp_path / "materialized",
    )
    assert [i.reference for i in readiness.images] == [
        f"{task.archive_digest}/environment/main",
        f"{task.archive_digest}/tests/main",
    ]
    assert reads == [task.archive_digest]
    assert readiness.ready
    assert [i.action for i in readiness.images] == ["build_on_run", "build_on_run"]


async def test_individual_and_group_admission_ignore_stale_source_alias_index(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from test_aws_sandbox_preflight import configured

    from ge_core.models.review import ReviewState

    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    task.state = ReviewState.ACCEPTED
    task.runtime_image_references = ["stale-local-alias:1"]
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *a, **kw: []
    )
    selection = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
    _, individual = await resolve_sandbox(
        selection,
        settings=Settings(),
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )
    grouped = await resolve_run_group_sandboxes(
        selection,
        settings=Settings(),
        tasks=[task],
        session=session,
        storage=bundle_storage,
        bundle_root=tmp_path / "materialized",
    )
    assert not individual.get("images")
    assert not grouped[0][1].get("images")
    provider, aws = await resolve_sandbox(
        SandboxSelection(provider="awsbatch"),
        settings=configured(),
        storage=bundle_storage,
        task=task,
        bundle_root=tmp_path / "materialized",
        session=session,
    )
    assert provider == "awsbatch"
    assert aws["images"] == {}


async def test_optional_base_mapping_is_used_only_while_live(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    from ge_api.db.tables.catalog import EnvironmentImage
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    repository = "registry.example/base/alpine"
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
            assert refs == {mapped}
            return refs if stale else set()

        _, individual = await resolve_sandbox(
            selection,
            settings=Settings(),
            storage=bundle_storage,
            task=task,
            bundle_root=tmp_path / "materialized",
            session=session,
            image_liveness=liveness,
        )
        grouped = await resolve_run_group_sandboxes(
            selection,
            settings=Settings(),
            tasks=[task],
            session=session,
            storage=bundle_storage,
            bundle_root=tmp_path / "materialized",
            image_liveness=liveness,
        )
        expected = {} if stale else {"alpine:3.22": mapped}
        assert individual.get("images", {}) == expected
        assert grouped[0][1].get("images", {}) == expected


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
        (selection, Settings()),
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
            settings=Settings(),
            tasks=[task],
            session=session,
            storage=bundle_storage,
            bundle_root=tmp_path / "materialized",
        )
