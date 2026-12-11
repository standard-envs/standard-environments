"""Compose admission and cancellation at sandbox submit."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

TASK_TOML = """schema_version = "1.4"
[task]
name = "t"
version = "1.0.0"
description = "d"
authors = []
keywords = []
[metadata]
"""


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
async def test_compose_validation_allows_event_loop_progress(
    tmp_path, monkeypatch, provider, group
):
    """A slow Compose validator does not block unrelated event-loop callbacks."""
    import asyncio
    import threading

    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        TASK_TOML + '[environment]\ndocker_image="test:1"\n'
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    loop = asyncio.get_running_loop()
    progressed = threading.Event()
    observed = []

    def validate(_root):
        """Wait briefly for the event-loop callback scheduled during validation."""
        progressed.clear()
        loop.call_soon_threadsafe(progressed.set)
        observed.append(progressed.wait(timeout=0.25))

    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    monkeypatch.setattr(
        sandbox,
        "registry_image_map",
        AsyncMock(return_value=({"test:1": "registry/test@sha256:" + "a" * 64}, [])),
    )
    monkeypatch.setattr(
        sandbox, "registry_image_bindings", AsyncMock(return_value=({}, [], set()))
    )
    selection = SandboxSelection(provider=provider)
    kwargs = dict(settings=Settings(), storage=storage, session=AsyncMock())
    if group:
        await sandbox.resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
    else:
        await sandbox.resolve_sandbox(selection, task=task, **kwargs)
    assert observed and all(observed)


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
async def test_cancelled_compose_validation_finishes_before_view_closes(
    tmp_path, monkeypatch, provider, group
):
    """Cancellation drains in-flight validation before the admission view exits."""
    import asyncio
    import threading
    from contextlib import asynccontextmanager

    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_core.config import Settings

    (tmp_path / "task.toml").write_text(TASK_TOML + "[environment]\n")
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    observed = []

    def validate(_root):
        """Keep the view in use until the test releases the worker."""
        started.set()
        release.wait(timeout=1)
        observed.append(closed.is_set())

    @asynccontextmanager
    async def view(_storage, _digest):
        """Record when the acquired admission view is released."""
        try:
            yield tmp_path
        finally:
            closed.set()

    monkeypatch.setattr(sandbox, "admission_view", view)
    monkeypatch.setattr(sandbox, "validate_task_compose", validate)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    task = SimpleNamespace(task_id=None, org="example", archive_digest="sha256:fixture")
    selection = SandboxSelection(provider=provider)
    kwargs = dict(settings=Settings(), storage=object(), session=AsyncMock())
    pending = asyncio.create_task(
        sandbox.resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
        if group
        else sandbox.resolve_sandbox(selection, task=task, **kwargs)
    )
    try:
        assert await asyncio.to_thread(started.wait, 2)
        pending.cancel()
        await asyncio.sleep(0.02)
        assert not closed.is_set()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert closed.is_set() and observed == [False]


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
async def test_unresolved_compose_build_argument_refused_before_publish(
    tmp_path, monkeypatch, provider, group
):
    """An interpolated reachable base refuses submit before image publication."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    (root / "environment/side").mkdir(parents=True)
    (root / "task.toml").write_text(
        TASK_TOML + '[environment]\ndocker_image="test:1"\n'
    )
    (root / "environment/side/Dockerfile").write_text(
        "ARG BASE=default:1\nFROM ${BASE}\n"
    )
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    build:\n      context: ./side\n"
        "      args: {BASE: '${UNSET_BASE}'}\n"
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    mapping = AsyncMock(return_value=({}, ["test:1"]))
    binding = AsyncMock(return_value=({}, ["test:1"], set()))
    publisher = AsyncMock(return_value=("workflow", "run"))
    monkeypatch.setattr(sandbox, "registry_image_map", mapping)
    monkeypatch.setattr(sandbox, "registry_image_bindings", binding)
    selection = SandboxSelection(provider=provider)
    kwargs = dict(
        settings=Settings(),
        storage=storage,
        session=AsyncMock(),
        image_publisher=publisher,
    )
    with pytest.raises(JobSubmissionRefused, match="interpolated Compose build arg"):
        if group:
            await sandbox.resolve_run_group_sandboxes(selection, tasks=[task], **kwargs)
        else:
            await sandbox.resolve_sandbox(selection, task=task, **kwargs)
    mapping.assert_not_awaited()
    binding.assert_not_awaited()
    publisher.assert_not_awaited()


async def test_runtime_index_propagates_unresolved_compose_argument(
    tmp_path, monkeypatch
):
    """Unresolved Compose bases cannot become silently unindexed runtime facts."""
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.harbor.image_sources import UnresolvedComposeBuildArgument

    def refuse(_root, *, references=None):
        """Simulate the dependency parser's unresolved interpolation."""
        raise UnresolvedComposeBuildArgument("interpolated Compose build arg")

    monkeypatch.setattr(sandbox, "inspect_task_runtime", refuse)
    with pytest.raises(JobSubmissionRefused, match="interpolated Compose build arg"):
        await sandbox._retain_runtime(SimpleNamespace(org="example"), tmp_path)


async def test_pinned_image_inspection_refuses_before_mapping(tmp_path, monkeypatch):
    """An unresolved base in the pinned-reference pass cannot reach mapping."""
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.harbor.image_sources import UnresolvedComposeBuildArgument

    (tmp_path / "task.toml").write_text(TASK_TOML + "[environment]\n")

    def inspect(_root, *, include_pinned=False):
        """Fail only the pinned-image inspection."""
        if include_pinned:
            raise UnresolvedComposeBuildArgument("interpolated Compose build arg")
        return ()

    mapping = AsyncMock()
    monkeypatch.setattr(sandbox, "inspect_image_references", inspect)
    monkeypatch.setattr(sandbox, "registry_image_bindings", mapping)
    with pytest.raises(JobSubmissionRefused, match="interpolated Compose build arg"):
        sandbox._docker_image_facts_from(tmp_path, SimpleNamespace(task_id=None))
    mapping.assert_not_awaited()


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("feature", ["profiles", "additional_contexts"])
async def test_legacy_compose_profile_refused_before_image_mapping_or_publish(
    monkeypatch, tmp_path: Path, provider: str, group: bool, feature: str
) -> None:
    """Stored tasks predating Compose admission cannot trigger publication."""
    import ge_core.bundle as core_bundle
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        TASK_TOML + '[environment]\ndocker_image = "legacy-env:1"\n'
    )
    invalid = (
        "    profiles: [optional]\n"
        if feature == "profiles"
        else "    build: {context: ., additional_contexts: {extra: 'docker-image://other:1'}}\n"
    )
    (root / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    image: legacy-env:1\n" + invalid
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="legacy", archive_digest=digest)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    binding = AsyncMock(return_value=({}, ["legacy-env:1"], set()))
    mapping = AsyncMock(return_value=({}, ["legacy-env:1"]))
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_bindings", binding)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapping)
    publisher = AsyncMock(return_value=("workflow", "run"))
    discovery = []
    original_build_files = core_bundle.declared_build_files
    original_parse = core_bundle.parse_compose

    def record_parse(*args, **kwargs):
        """Record bounded parsing before recipe discovery."""
        result = original_parse(*args, **kwargs)
        discovery.append("bounded")
        return result

    def record_recipe_read(*args, **kwargs):
        """Verify recipe discovery follows bounded parsing."""
        discovery.append("recipe")
        assert discovery[-2] == "bounded"
        return original_build_files(*args, **kwargs)

    monkeypatch.setattr(core_bundle, "parse_compose", record_parse)
    monkeypatch.setattr(core_bundle, "declared_build_files", record_recipe_read)
    selection = SandboxSelection(provider=provider)
    kwargs = dict(
        settings=Settings(),
        session=AsyncMock(),
        storage=storage,
        image_publisher=publisher,
    )
    tasks = [task]
    if group:
        valid = tmp_path / "valid"
        (valid / "environment").mkdir(parents=True)
        (valid / "task.toml").write_text(
            TASK_TOML + '[environment]\ndocker_image = "another-legacy-env:1"\n'
        )
        valid_digest = (await storage.put_dir_layered(valid)).digest
        tasks.insert(
            0, SimpleNamespace(task_id=None, org="valid", archive_digest=valid_digest)
        )

    reason = "profiles" if feature == "profiles" else "build on service.*may set only"
    with pytest.raises(JobSubmissionRefused, match=reason):
        if group:
            await resolve_run_group_sandboxes(selection, tasks=tasks, **kwargs)
        else:
            await resolve_sandbox(selection, task=task, **kwargs)
    binding.assert_not_awaited()
    mapping.assert_not_awaited()
    publisher.assert_not_awaited()
    assert discovery


async def test_cancelled_group_drains_inflight_admission(monkeypatch):
    """Check that cancelled group drains inflight admission."""
    import asyncio

    from ge_api.schemas import SandboxSelection
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.config import Settings

    started = 0
    finished = 0
    ready = asyncio.Event()

    async def inspect(*_args, **_kwargs):
        """Block until the parent cancels the in-flight task."""
        nonlocal started, finished
        started += 1
        if started == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished += 1

    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox._group_facts", inspect)
    tasks = [
        SimpleNamespace(task_id=None, org="x", archive_digest=f"sha256:{n}")
        for n in range(2)
    ]
    pending = asyncio.create_task(
        resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch"),
            settings=Settings(),
            tasks=tasks,
            session=AsyncMock(),
            storage=object(),
        )
    )
    await ready.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert finished == started == 2


@pytest.mark.parametrize("role", ["environment", "steps/check/tests"])
def test_pull_policy_checks_executed_root_and_step_compose(tmp_path, role):
    """Check that pull policy checks executed root and step compose."""
    from ge_api.services.sandbox import _compose_pull_policies

    (tmp_path / "task.toml").write_text(
        '[verifier]\nenvironment_mode="separate"\n[[steps]]\nname="check"\n'
    )
    directory = tmp_path / role
    directory.mkdir(parents=True)
    (directory / "docker-compose.yaml").write_text(
        "services:\n  side:\n    pull_policy: !override always\n"
    )
    assert _compose_pull_policies(tmp_path) == {"side": "always"}
    (directory / "docker-compose.yaml").unlink()
    (directory / "docker-compose.yml").write_text(
        "services:\n  side:\n    pull_policy: always\n"
    )
    assert _compose_pull_policies(tmp_path) == {}


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("role", ["environment", "steps/check/tests"])
async def test_executed_compose_repull_refused_before_publish(
    tmp_path, monkeypatch, provider, role
):
    """Check that executed compose repull refused before publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        TASK_TOML + '[environment]\ndocker_image="agent:1"\n'
        '[verifier]\nenvironment_mode="separate"\n[[steps]]\nname="check"\n'
    )
    directory = root / role
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "docker-compose.yaml").write_text(
        "services:\n  side:\n    image: helper:1\n    pull_policy: !override always\n"
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    publisher = AsyncMock(return_value=("workflow", "run"))
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    with pytest.raises(JobSubmissionRefused, match="pull_policy.*always"):
        await resolve_sandbox(
            SandboxSelection(provider=provider),
            settings=Settings(),
            storage=storage,
            task=task,
            session=AsyncMock(),
            image_publisher=publisher,
        )
    publisher.assert_not_awaited()


def test_pull_policy_ignores_tests_compose_for_shared_verifier(tmp_path):
    """Shared verifiers ignore tests/docker-compose.yaml since Harbor skips it."""
    from ge_api.services.sandbox import _compose_pull_policies

    (tmp_path / "task.toml").write_text(
        '[verifier]\nenvironment_mode = "shared"\n[environment]\ndocker_image = "a:1"\n'
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    pull_policy: build\n  side:\n    pull_policy: always\n"
    )
    assert _compose_pull_policies(tmp_path) == {}
