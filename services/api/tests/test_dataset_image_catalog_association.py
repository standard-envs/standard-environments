"""Catalog associations for automatic dataset image publication."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import PurePosixPath

import pytest
import sqlalchemy as sa
from test_dataset_images import (
    DIGEST,
    MISSING,
    OK,
    REGISTRY,
    FakeShell,
    _definition,
    _imported,
    publisher,
)
from test_dataset_images import catalog_session as catalog_session

from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.services import dataset_images as di
from ge_api.services.dataset_images import ImagePublishError, ShellResult


@pytest.mark.parametrize("catalog_id", ["squat", "upstream/squat"])
@pytest.mark.parametrize("mode", ["lookup", "plan", "batch", "apply", "force"])
async def test_claimed_catalog_slug_does_not_authorize_host_publication(
    session, users, catalog_id: str, mode: str
) -> None:
    """A contributor's claim cannot turn an unrelated catalog into host authority."""
    from ge_api.db.tables.tasks import Task
    from ge_api.services.orgs import org_refusal
    from ge_core.models.review import ReviewState

    await _definition(session, catalog_id, "catalog-dir")
    assert await org_refusal(session, "dev-contributor", "squat", "task") is None
    session.add(
        Task(
            org="squat",
            name="task",
            version=1,
            digest="sha256:" + "a" * 64,
            contributor_id="dev-contributor",
            title="Squatted task",
            domain="office",
            state=ReviewState.DRAFT,
        )
    )
    await session.flush()
    build = FakeShell(("docker image inspect", ShellResult(0, "amd64", "")))
    registry = FakeShell(("imagetools inspect", MISSING))
    pub = publisher(build, registry)

    if mode == "lookup":
        assert await di.dataset_dir_for(session, "squat") == "squat"
    elif mode == "plan":
        with pytest.raises(ImagePublishError, match="image_unbuildable"):
            await pub.plan(
                "private-env:1", "catalog-dir", dataset="squat", session=session
            )
    elif mode == "batch":
        plans = [
            plan
            async for plan in pub.plans(
                ["private-env:1"], "catalog-dir", dataset="squat", session=session
            )
        ]
        assert len(plans) == 1 and isinstance(plans[0], ImagePublishError)
        assert plans[0].code == "image_unbuildable"
    elif mode == "apply":
        with pytest.raises(ImagePublishError, match="image_unbuildable"):
            await pub.apply(
                di.ImagePlan(
                    "private-env:1",
                    "push",
                    f"{REGISTRY}/private-env:1",
                    dataset="squat",
                    dataset_dir="catalog-dir",
                ),
                session,
            )
    else:
        live = FakeShell(("imagetools inspect", ShellResult(0, DIGEST, "")))
        mapped = f"{REGISTRY}/private-env@{DIGEST}"
        plan = await publisher(build, live).plan(
            "private-env:1",
            "catalog-dir",
            dataset="squat",
            session=session,
            mapped={"private-env:1": mapped},
            force=True,
        )
        assert plan.action == "mapped" and plan.registry_ref == mapped
    assert build.commands == []


async def test_catalog_id_requires_imported_membership_for_host_publication(
    session, users
) -> None:
    """The post-import child can publish by full catalog ID, never before import."""
    await _definition(session, "owner/source", "source-dir")
    build = FakeShell(("docker image inspect", ShellResult(0, "amd64", "")))
    registry = FakeShell(("imagetools inspect", MISSING))
    pub = publisher(build, registry)
    assert await di.dataset_dir_for(session, "owner/source") == "owner/source"
    with pytest.raises(ImagePublishError, match="image_unbuildable"):
        await pub.plan(
            "source-env:1", "source-dir", dataset="owner/source", session=session
        )
    assert build.commands == []

    await _imported(session, "owner/source", "real-org", "source")
    assert await di.dataset_dir_for(session, "owner/source") == "source-dir"
    plan = await pub.plan(
        "source-env:1", "source-dir", dataset="owner/source", session=session
    )
    assert plan.action == "push"


async def test_readiness_resolves_catalog_once_per_planning_pass(
    session, bundle_storage, tmp_path
) -> None:
    """A real multi-image portfolio uses one catalog lookup per readiness pass."""
    await _definition(session, "measured/measured", "measured")
    references = [f"measured-image-{index}:1" for index in range(24)]
    portfolio = "images = [" + ", ".join(f'"{ref}"' for ref in references) + "]"
    build = FakeShell(("portfolio.toml", ShellResult(0, portfolio, "")))
    registry = FakeShell(("imagetools inspect", ShellResult(0, DIGEST, "")))
    pub = publisher(build, registry)
    connection = session.bind.sync_connection
    queries = []

    def before_execute(_conn, _cursor, statement, _parameters, _context, _many):
        """Count executed active-catalog SQL statements."""
        if "dataset_pipeline_definitions" in statement.lower():
            queries.append(statement)

    async def read():
        """Exercise production readiness with a real DB and a local fake registry."""
        return await di.dataset_images_ready(
            session,
            bundle_storage,
            pub,
            dataset="measured",
            dataset_dir="measured",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=build,
            bundle_root=tmp_path / "bundles",
            planning=True,
        )

    await read()  # Warm the DB connection, query plans, and Python imports.
    sa.event.listen(connection, "before_cursor_execute", before_execute)
    measurements = []
    try:
        for _ in range(3):
            queries.clear()
            start = time.perf_counter()
            result = await read()
            elapsed = time.perf_counter() - start
            assert [image.reference for image in result.images] == references
            assert all(image.action == "record" for image in result.images)
            measurements.append((round(elapsed, 6), len(queries)))
    finally:
        sa.event.remove(connection, "before_cursor_execute", before_execute)
    print(f"readiness measured 24 refs, warm DB/fake registry: {measurements}")
    assert [count for _, count in measurements] == [1, 1, 1]


async def test_inventory_for_a_stored_org_without_a_catalog_reads_its_index(
    session, users, bundle_storage, tmp_path
) -> None:
    """Stored-task orgs can record existing images without a local catalog."""
    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.ports.identity import Principal, Role

    root = write_bundle(tmp_path / "task", name="private-org/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            "[environment]\n", '[environment]\ndocker_image = "private-env:1"\n', 1
        )
    )
    await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        root,
        layered=True,
    )
    # A different catalog can use the same directory name without owning this org.
    await _definition(session, "another-org/source", "private-org")
    await session.flush()
    refs = await di.dataset_image_references(
        session,
        bundle_storage,
        dataset="private-org",
        dataset_dir="private-org",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=FakeShell(
            (
                "cat /catalog/private-org/portfolio.toml",
                ShellResult(3, "", "catalog_dir_missing"),
            )
        ),
        bundle_root=tmp_path / "bundles",
    )
    assert "private-env:1" in refs


async def test_inventory_refuses_a_missing_registered_catalog_even_with_stored_tasks(
    session, users, bundle_storage, tmp_path
) -> None:
    """A known catalog's missing directory remains a structural failure."""
    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.ports.identity import Principal, Role

    root = write_bundle(tmp_path / "task", name="registered/task")
    await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        root,
        layered=True,
    )
    await _definition(session, "registered/registered", "registered")
    await _imported(session, "registered/registered", "registered", "registered")
    await session.flush()
    with pytest.raises(ImagePublishError, match="catalog_dir_missing"):
        await di.dataset_image_references(
            session,
            bundle_storage,
            dataset="registered",
            dataset_dir="registered",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=FakeShell(
                (
                    "cat /catalog/registered/portfolio.toml",
                    ShellResult(3, "", "catalog_dir_missing"),
                )
            ),
            bundle_root=tmp_path / "bundles",
        )


@pytest.mark.parametrize("force", [False, True])
async def test_uncataloged_stored_task_cannot_publish_host_cache(
    session, users, bundle_storage, tmp_path, monkeypatch, force
) -> None:
    """A contributor's missing-catalog task cannot publish a same-tag host image."""
    from temporalio.exceptions import ApplicationError

    from ge_api.services.bundles import ingest_bundle
    from ge_api.testing import write_bundle
    from ge_core.ports.identity import Principal, Role
    from ge_orchestrator import image_activities
    from ge_orchestrator.image_workflow import ImagePublishRequest

    root = write_bundle(tmp_path / "task", name="private-org/task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            "[environment]\n", '[environment]\ndocker_image = "private-env:1"\n', 1
        )
    )
    await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
        root,
        layered=True,
    )
    await session.flush()
    build = FakeShell(
        (
            "cat /catalog/private-org/portfolio.toml",
            ShellResult(3, "", "catalog_dir_missing"),
        ),
        ("docker image inspect", ShellResult(0, "amd64\n", "")),
        ("docker tag", OK),
        ("./build.sh", OK),
    )
    registry = FakeShell(("imagetools inspect", MISSING))
    pub = publisher(build, registry)
    readiness = await di.dataset_images_ready(
        session,
        bundle_storage,
        pub,
        dataset="private-org",
        dataset_dir="private-org",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=build,
        bundle_root=tmp_path / "bundles",
        force=force,
    )
    image = next(i for i in readiness.images if i.reference == "private-env:1")
    assert (image.action, image.detail) == (None, "image_unbuildable")

    @contextlib.asynccontextmanager
    async def scope(_settings):
        """Use the fixture transaction for the actual publish activity."""
        yield session

    monkeypatch.setattr(image_activities, "session_scope", scope)
    monkeypatch.setattr(image_activities.activity, "heartbeat", lambda *_: None)
    monkeypatch.setattr(image_activities.ImageActivities, "_publisher", lambda _: pub)
    activities = image_activities.ImageActivities.__new__(
        image_activities.ImageActivities
    )
    activities._settings = object()
    activities._build_lock = asyncio.Lock()
    with pytest.raises(ApplicationError) as exc:
        await activities.publish(
            ImagePublishRequest("private-org", "private-org", "private-env:1", force)
        )
    assert exc.value.type == "image_unbuildable" and exc.value.non_retryable
    assert not build.ran("docker image inspect")
    assert not build.ran("docker tag")
    assert not build.ran("./build.sh")


@pytest.mark.parametrize("force", [False, True])
async def test_uncataloged_org_records_existing_registry_tag_without_host_access(
    session, force
) -> None:
    """Registry-only recovery records the exact digest even for a forced request."""
    build = FakeShell()
    registry = FakeShell(("imagetools inspect", ShellResult(0, DIGEST, "")))
    pub = publisher(build, registry)
    plan = await pub.plan(
        "private-env:1",
        "private-org",
        dataset="private-org",
        session=session,
        force=force,
    )
    assert (plan.action, plan.digest) == ("record", DIGEST)
    outcome = await pub.apply(plan, session)
    assert outcome.mapped == f"{REGISTRY}/private-env@{DIGEST}"
    assert build.commands == []
    row = await session.scalar(
        sa.select(EnvironmentImage).where(EnvironmentImage.reference == "private-env:1")
    )
    assert row is not None and row.resolved_digest == DIGEST


@pytest.mark.parametrize("force", [False, True])
async def test_uncataloged_org_keeps_a_live_existing_mapping(session, force) -> None:
    """A forced registry-only request may keep a live pinned mapping."""
    build = FakeShell()
    registry = FakeShell(("imagetools inspect", ShellResult(0, DIGEST, "")))
    mapped = f"{REGISTRY}/private-env@{DIGEST}"
    plan = await publisher(build, registry).plan(
        "private-env:1",
        "private-org",
        dataset="private-org",
        session=session,
        force=force,
        mapped={"private-env:1": mapped},
    )
    assert (plan.action, plan.registry_ref) == ("mapped", mapped)
    assert build.commands == []


@pytest.mark.parametrize("case", ["missing", "mismatch", "deactivated", "build-dir"])
async def test_apply_rechecks_catalog_association_before_host_publication(
    session, catalog_session, case
) -> None:
    """A forged or stale plan cannot publish after association checks fail."""
    from ge_api.db.tables.dataset_pipelines import DatasetPipelineDefinition

    dataset = None if case == "missing" else "ds"
    dataset_dir = "other" if case == "mismatch" else "ds"
    action = "build" if case == "build-dir" else "push"
    plan = di.ImagePlan(
        "ds-env:1",
        action,
        f"{REGISTRY}/ds-env:1",
        dataset=dataset,
        dataset_dir=dataset_dir,
        build_dir="/catalog/other" if action == "build" else None,
    )
    if case == "deactivated":
        await session.execute(
            sa.update(DatasetPipelineDefinition)
            .where(DatasetPipelineDefinition.catalog_dataset_id == "ds/ds")
            .values(active=False)
        )
        await session.flush()
    build = FakeShell(("docker tag", OK), ("./build.sh", OK))
    with pytest.raises(ImagePublishError, match="image_unbuildable"):
        await publisher(build, FakeShell()).apply(plan, session)
    assert build.commands == []


async def test_plan_rejects_a_mismatched_catalog_directory_before_host_inspect(
    catalog_session,
) -> None:
    """A catalog association cannot authorize a different directory's cache."""
    build = FakeShell(("docker image inspect", ShellResult(0, "amd64", "")))
    registry = FakeShell(("imagetools inspect", MISSING))
    with pytest.raises(ImagePublishError, match="image_unbuildable"):
        await publisher(build, registry).plan(
            "ds-env:1", "ds-dir", dataset="ds", session=catalog_session
        )
    assert build.commands == []
