"""Source inventory refusals across direct and activity callers."""

from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from temporalio.exceptions import ApplicationError

from ge_api.services import dataset_images as di
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.harbor import image_sources
from ge_orchestrator import image_activities as ia
from ge_orchestrator.image_workflow import DatasetImagesInput


@pytest.fixture
async def source_inventory(tmp_path):
    """Return an accepted stored source bundle and a real local storage view."""
    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n'
        '[environment]\ndocker_image="task:1"\n'
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [(True, digest, None, "on_demand")]
            )
        )
    )
    shell = SimpleNamespace(
        run=AsyncMock(return_value=di.ShellResult(0, "images = []", ""))
    )
    return session, storage, digest, shell


@pytest.mark.parametrize("caller", ["references", "builds"])
async def test_source_budget_refused_by_direct_inventory(
    source_inventory, tmp_path, monkeypatch, caller
):
    """Both public inventory entry points expose a named source refusal."""
    session, storage, digest, shell = source_inventory
    monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", 1)
    with pytest.raises(di.ImagePublishError) as exc:
        if caller == "references":
            await di.dataset_image_references(
                session,
                storage,
                dataset="ds",
                dataset_dir="ds",
                catalog_root=PurePosixPath("/catalog"),
                build_shell=shell,
                bundle_root=tmp_path,
            )
        else:
            await di.dataset_source_builds(
                session, storage, dataset="ds", bundle_root=tmp_path
            )
    assert exc.value.code == "source_image_invalid"
    assert digest in exc.value.detail and "budget exceeded" in exc.value.detail
    assert isinstance(exc.value.__cause__, image_sources.ImageReferenceBudgetError)


async def test_inventory_activity_marks_source_budget_non_retryable(
    source_inventory, tmp_path, monkeypatch
):
    """The actual inventory activity translates deterministic source failures."""
    session, storage, digest, shell = source_inventory
    monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", 1)

    @asynccontextmanager
    async def scope(_settings):
        """Supply the stored-task session to the activity."""
        yield session

    monkeypatch.setattr(ia, "session_scope", scope)
    monkeypatch.setattr(ia, "build_object_storage", lambda _: storage)
    monkeypatch.setattr(ia, "dataset_dir_for", AsyncMock(return_value="ds"))
    monkeypatch.setattr(ia.activity, "heartbeat", lambda *_: None)
    mapping = AsyncMock()
    monkeypatch.setattr(ia, "current_mapping", mapping)
    acts = ia.ImageActivities.__new__(ia.ImageActivities)
    acts._settings = SimpleNamespace(dataset_catalog_root="/catalog")
    acts._core = SimpleNamespace(bundle_root=tmp_path)
    acts._shell = shell
    with pytest.raises(ApplicationError) as exc:
        await acts.inventory(DatasetImagesInput(dataset="ds", force=False))
    assert exc.value.type == "source_image_invalid" and exc.value.non_retryable
    assert digest in str(exc.value) and "budget exceeded" in str(exc.value)
    mapping.assert_not_awaited()


async def test_inventory_does_not_convert_unknown_value_error(
    source_inventory, tmp_path, monkeypatch
):
    """Unexpected implementation errors retain their original type and message."""
    session, storage, _, _ = source_inventory

    def fail(_root):
        """Simulate an unrelated programming error."""
        raise ValueError("unexpected error")

    monkeypatch.setattr(di, "inspect_image_sources", fail)
    with pytest.raises(ValueError, match="unexpected error"):
        await di.dataset_source_builds(
            session, storage, dataset="ds", bundle_root=tmp_path
        )


async def test_unaccepted_on_demand_source_is_not_inventoried(
    source_inventory, tmp_path, monkeypatch
):
    """An unaccepted source task never enters source inspection."""
    session, storage, digest, _ = source_inventory
    session.execute.return_value = SimpleNamespace(
        all=lambda: [(False, digest, None, "on_demand")]
    )
    inspect = AsyncMock()
    monkeypatch.setattr(di, "inspect_image_sources", inspect)
    assert (
        await di.dataset_source_builds(
            session, storage, dataset="ds", bundle_root=tmp_path
        )
        == []
    )
    inspect.assert_not_called()


async def test_invalid_source_approval_remains_refused(
    source_inventory, tmp_path, monkeypatch
):
    """Successful source inspection still requires approved source images."""
    session, storage, _, _ = source_inventory
    monkeypatch.setattr(di, "read_build_network_policy", lambda _: None)
    with pytest.raises(di.ImagePublishError) as exc:
        await di.dataset_source_builds(
            session, storage, dataset="ds", bundle_root=tmp_path
        )
    assert exc.value.code == "source_image_approval"


@pytest.fixture
async def ordinary_inventory(tmp_path):
    """Return an unindexed ordinary bundle with a real local storage view."""
    root = tmp_path / "ordinary"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[environment]\ndocker_image="task:1"\n')
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  a: {image: a:1}\n  b: {image: b:1}\n"
    )
    storage = LocalFileStorage(tmp_path / "cas-ordinary")
    digest = (await storage.put_dir_layered(root)).digest
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [(True, digest, None, None)])
        )
    )
    shell = SimpleNamespace(
        run=AsyncMock(return_value=di.ShellResult(0, "images = []", ""))
    )
    return session, storage, digest, shell


@pytest.mark.parametrize("fixture", ["source_inventory", "ordinary_inventory"])
@pytest.mark.parametrize("boundary", ["direct", "activity"])
@pytest.mark.parametrize("cap", ["dependencies", "view_files", "view_bytes", "file"])
async def test_inventory_view_and_image_caps(
    fixture, boundary, cap, source_inventory, ordinary_inventory, tmp_path, monkeypatch
):
    """Both stored-task kinds report view and dependency caps deterministically."""
    from ge_core import task_tree

    session, storage, digest, shell = (
        source_inventory if fixture == "source_inventory" else ordinary_inventory
    )
    if cap == "dependencies":
        monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", 1)
        expected = "source_image_invalid"
        message = "budget exceeded"
    elif cap == "view_files":
        monkeypatch.setattr(task_tree, "MAX_EXPANDED_VIEW_FILES", 0)
        expected = "bundle_inventory_too_large"
        message = "expanded view"
    elif cap == "view_bytes":
        monkeypatch.setattr(task_tree, "MAX_EXPANDED_VIEW_BYTES", 0)
        expected = "bundle_inventory_too_large"
        message = "expanded view"
    else:
        monkeypatch.setattr(task_tree, "SMALL_OBJECT_BYTES", 1)
        expected = "bundle_inventory_too_large"
        message = "byte cap"

    if boundary == "direct":
        with pytest.raises(di.ImagePublishError) as exc:
            await di.dataset_source_builds(
                session, storage, dataset="ds", bundle_root=tmp_path
            )
        assert (
            exc.value.code == expected
            and digest in exc.value.detail
            and message in exc.value.detail
        )
    else:

        @asynccontextmanager
        async def scope(_settings):
            """Supply the stored-task session to the activity."""
            yield session

        monkeypatch.setattr(ia, "session_scope", scope)
        monkeypatch.setattr(ia, "build_object_storage", lambda _: storage)
        monkeypatch.setattr(ia, "dataset_dir_for", AsyncMock(return_value="ds"))
        acts = ia.ImageActivities.__new__(ia.ImageActivities)
        acts._settings = SimpleNamespace(dataset_catalog_root="/catalog")
        acts._core = SimpleNamespace(bundle_root=tmp_path)
        acts._shell = shell
        with pytest.raises(ApplicationError) as exc:
            await acts.inventory(DatasetImagesInput(dataset="ds", force=False))
        assert exc.value.type == expected and exc.value.non_retryable
        assert digest in str(exc.value) and message in str(exc.value)


@pytest.mark.parametrize("matching", [False, True])
async def test_digest_pinned_registry_plan_records_only_a_matching_digest(
    tmp_path, monkeypatch, matching
):
    """A pin's path is probed by tag, which may be another version: no row is written
    for one, and Docker pulls the pin instead of the publish failing."""
    alias = "docker.io/library/alpine@sha256:" + "a" * 64
    digest = "sha256:" + ("a" if matching else "b") * 64
    registry_ref = "registry.example/project/alpine:latest"
    shell = SimpleNamespace(
        run=AsyncMock(side_effect=AssertionError("unexpected shell call"))
    )
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=True))
    monkeypatch.setattr(pub, "registry_digest", AsyncMock(return_value=digest))
    record = AsyncMock()
    monkeypatch.setattr(di, "record_image", record)
    session = AsyncMock()
    plan = await pub.plan(alias, "ds", dataset="ds", session=session)
    outcome = await pub.apply(plan, session)
    if matching:
        assert plan.action == "record" and plan.digest == digest
        assert outcome.mapped == f"registry.example/project/library/alpine@{digest}"
        record.assert_awaited_once()
    else:
        assert (plan.action, outcome.mapped) == ("mapped", alias)
        record.assert_not_awaited()
    with pytest.raises(di.ImagePublishError, match="image_digest_mismatch"):
        await di.record_registry_image(session, alias, registry_ref, "sha256:short")


async def test_a_pin_with_no_registry_copy_has_nothing_to_publish(monkeypatch):
    """freecad failed its org's whole publish here; with no catalog and no mirror,
    Docker pulls the pin at runtime and every other image still publishes."""
    alias = "condaforge/miniforge3@sha256:" + "a" * 64
    shell = SimpleNamespace(
        run=AsyncMock(side_effect=AssertionError("unexpected shell call"))
    )
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=False))
    monkeypatch.setattr(pub, "registry_digest", AsyncMock(return_value=None))
    plan = await pub.plan(alias, "ds", dataset="ds", session=AsyncMock())
    assert (plan.action, plan.registry_ref) == ("mapped", alias)
    outcome = await pub.apply(plan, AsyncMock())
    assert (outcome.action, outcome.mapped) == ("mapped", alias)


async def test_a_mapping_to_another_digest_passes_inventory_and_readiness(
    tmp_path, monkeypatch
):
    """A row naming the pin's amd64 manifest maps; one with no digest does not."""
    alias = "docker.io/library/alpine@sha256:" + "a" * 64
    target = "registry.example/project/alpine@sha256:" + "b" * 64
    monkeypatch.setattr(
        di,
        "registry_image_map",
        AsyncMock(return_value=({alias: "registry.example/alpine:1"}, [])),
    )
    with pytest.raises(di.ImagePublishError, match="image_digest_mismatch"):
        await di.current_mapping(AsyncMock(), [alias])
    monkeypatch.setattr(
        di, "registry_image_map", AsyncMock(return_value=({alias: target}, []))
    )
    assert await di.current_mapping(AsyncMock(), [alias]) == {alias: target}
    shell = SimpleNamespace(
        run=AsyncMock(side_effect=AssertionError("unexpected shell call"))
    )
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=True))
    monkeypatch.setattr(
        pub, "registry_digest", AsyncMock(return_value="sha256:" + "b" * 64)
    )
    plan = await pub.plan(
        alias, "ds", dataset="ds", session=AsyncMock(), mapped={alias: target}
    )
    assert (plan.action, plan.registry_ref) == ("mapped", target)


async def test_bare_image_id_alias_remains_supported(monkeypatch):
    """An image ID alias is not treated as a repository digest pin."""
    alias = "sha256:" + "a" * 64
    record = AsyncMock()
    monkeypatch.setattr(di, "record_image", record)
    result = await di.record_registry_image(
        AsyncMock(),
        alias,
        "registry.example/project/image:latest",
        "sha256:" + "b" * 64,
    )
    assert result.endswith("@sha256:" + "b" * 64)
    record.assert_awaited_once()


@pytest.mark.parametrize("action", ["build", "push"])
async def test_digest_alias_cannot_publish_unverified_host_image(monkeypatch, action):
    """A forged host plan cannot publish under an unverified digest alias."""
    alias = "docker.io/library/alpine@sha256:" + "a" * 64
    shell = AsyncMock()
    shell.run.side_effect = AssertionError("unexpected host or registry call")
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(
        pub, "registry_digest", AsyncMock(return_value="sha256:" + "b" * 64)
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=True))
    plan = di.ImagePlan(
        alias,
        action,
        "registry.example/project/alpine:latest",
        build_dir="/catalog/ds",
        dataset="ds",
        dataset_dir="ds",
    )
    with pytest.raises(di.ImagePublishError, match="image_digest_mismatch"):
        await pub.apply(plan, AsyncMock())
    shell.run.assert_not_awaited()


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("outcome", ["matching", "mismatched", "absent"])
async def test_forced_digest_alias_records_a_matching_manifest_or_stays_as_written(
    monkeypatch, mapped, outcome
):
    """Forced immutable aliases never record another digest or take a host build."""
    alias = "docker.io/library/alpine@sha256:" + "a" * 64
    target = "registry.example/project/library/alpine@sha256:" + "a" * 64
    digest = {
        "matching": "sha256:" + "a" * 64,
        "mismatched": "sha256:" + "b" * 64,
        "absent": None,
    }[outcome]
    shell = SimpleNamespace(
        run=AsyncMock(side_effect=AssertionError("unexpected shell call"))
    )
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=True))
    probe = AsyncMock(return_value=digest)
    monkeypatch.setattr(pub, "registry_digest", probe)
    kwargs = dict(
        dataset="ds",
        session=AsyncMock(),
        mapped={alias: target} if mapped else {},
        force=True,
    )
    plan = await pub.plan(alias, "ds", **kwargs)
    if outcome == "matching":
        assert plan.action == "record" and plan.digest == digest
    else:
        assert (plan.action, plan.registry_ref) == ("mapped", alias)
    probe.assert_awaited_once_with("registry.example/project/library/alpine:latest")
    shell.run.assert_not_awaited()


@pytest.mark.parametrize("reference", ["alpine:latest", "sha256:" + "a" * 64])
async def test_force_mutable_and_bare_id_still_choose_host_publish(
    monkeypatch, reference
):
    """Force keeps existing host publication behavior for non-repository pins."""
    shell = SimpleNamespace(
        run=AsyncMock(side_effect=AssertionError("unexpected shell call"))
    )
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=True))
    probe = AsyncMock(side_effect=AssertionError("unexpected registry probe"))
    monkeypatch.setattr(pub, "registry_digest", probe)
    monkeypatch.setattr(pub, "_host_architecture", AsyncMock(return_value="amd64"))
    plan = await pub.plan(
        reference, "ds", dataset="ds", session=AsyncMock(), force=True
    )
    assert plan.action == "push"
    probe.assert_not_awaited()
    shell.run.assert_not_awaited()


async def test_publish_activity_marks_digest_mismatch_non_retryable_and_releases_lock(
    tmp_path, monkeypatch
):
    """A real plan refusal survives activity translation and frees the build slot."""
    import asyncio

    alias = "docker.io/library/alpine@sha256:" + "a" * 64
    shell = SimpleNamespace(
        run=AsyncMock(side_effect=AssertionError("unexpected shell call"))
    )
    pub = di.DatasetImagePublisher(
        registry="registry.example/project",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=shell,
        registry_shell=shell,
    )
    monkeypatch.setattr(di, "_catalog_associated", AsyncMock(return_value=True))
    probe = AsyncMock(return_value="sha256:" + "a" * 64)
    monkeypatch.setattr(pub, "registry_digest", probe)
    apply = AsyncMock(side_effect=AssertionError("unexpected apply"))
    monkeypatch.setattr(pub, "apply", apply)
    session = AsyncMock()

    @asynccontextmanager
    async def scope(_settings):
        """Supply the activity's isolated session."""
        yield session

    monkeypatch.setattr(ia, "session_scope", scope)
    monkeypatch.setattr(
        ia,
        "current_mapping",
        AsyncMock(return_value={alias: "registry.example/project/alpine:1"}),
    )
    monkeypatch.setattr(ia.activity, "heartbeat", lambda *_: None)
    acts = ia.ImageActivities.__new__(ia.ImageActivities)
    acts._settings = SimpleNamespace()
    acts._build_lock = asyncio.Lock()
    monkeypatch.setattr(acts, "_publisher", lambda: pub)
    request = ia.ImagePublishRequest(dataset="ds", dataset_dir="ds", reference=alias)
    with pytest.raises(ApplicationError) as exc:
        await acts.publish(request)
    assert exc.value.type == "image_digest_mismatch" and exc.value.non_retryable
    assert alias in str(exc.value)
    assert isinstance(exc.value.__cause__, di.ImagePublishError)
    assert not acts._build_lock.locked()
    probe.assert_not_awaited()
    apply.assert_not_awaited()
    shell.run.assert_not_awaited()
