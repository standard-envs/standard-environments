"""Image resource budgets and retained admission facts at sandbox submit."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_sandbox_compose_budget import TASK_TOML


async def test_two_docker_tasks_exceed_group_budget_before_publication(
    tmp_path, monkeypatch
):
    """Two individually acceptable tasks share one aggregate budget before publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    storage = LocalFileStorage(tmp_path / "cas")
    tasks = []
    for name in ("first", "other"):
        root = tmp_path / name
        root.mkdir()
        (root / "task.toml").write_text(
            TASK_TOML + f'[environment]\ndocker_image="{name}:1"\n'
        )
        digest = (await storage.put_dir_layered(root)).digest
        tasks.append(SimpleNamespace(task_id=None, org=name, archive_digest=digest))
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    monkeypatch.setattr(
        sandbox, "registry_image_bindings", AsyncMock(return_value=({}, ["x:1"], set()))
    )
    monkeypatch.setattr(
        sandbox, "registry_image_map", AsyncMock(return_value=({}, ["x:1"]))
    )
    publisher = AsyncMock(return_value=("workflow", "run"))
    observed = []
    charge = sandbox._GroupImageBudget.charge

    def record(self, work, refs):
        """Measure the one-task control's actual group work."""
        charge(self, work, refs)
        observed.append(self.work)

    monkeypatch.setattr(sandbox._GroupImageBudget, "charge", record)
    kwargs = dict(
        settings=Settings(),
        storage=storage,
        session=AsyncMock(),
        image_publisher=publisher,
    )
    selection = SandboxSelection(provider="docker")
    await sandbox.resolve_run_group_sandboxes(selection, tasks=[tasks[0]], **kwargs)
    assert observed and publisher.await_count == 1
    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_WORK", max(observed))
    publisher.reset_mock()
    with pytest.raises(JobSubmissionRefused, match="group image.*budget"):
        await sandbox.resolve_run_group_sandboxes(selection, tasks=tasks, **kwargs)
    publisher.assert_not_awaited()


async def test_partial_docker_mappings_are_charged_before_publication(
    tmp_path, monkeypatch
):
    """Partial image maps from individually valid tasks count toward the group cap."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings
    from ge_core.harbor.image_sources import image_work_budget

    storage = LocalFileStorage(tmp_path / "cas")
    tasks = []
    for name in ("first", "other"):
        root = tmp_path / name
        (root / "environment").mkdir(parents=True)
        (root / "task.toml").write_text(
            TASK_TOML + f'[environment]\ndocker_image="{name}:1"\n'
        )
        (root / "environment/docker-compose.yaml").write_text(
            f"services:\n  side: {{image: missing-{name}:1}}\n"
        )
        digest = (await storage.put_dir_layered(root)).digest
        tasks.append(SimpleNamespace(task_id=None, org=name, archive_digest=digest))
    target = "registry.example/" + "a" * 150 + "@sha256:" + "b" * 64

    async def bindings(_session, refs, **_kwargs):
        """Resolve one image and leave the sidecar for publication."""
        return {refs[0]: target}, [refs[1]], set()

    monkeypatch.setattr(sandbox, "registry_image_bindings", bindings)
    publisher = AsyncMock(return_value=("workflow", "run"))
    session = AsyncMock()
    initial_costs = []
    for task in tasks:
        with image_work_budget() as budget:
            facts = await sandbox._docker_task_facts(
                task, storage=storage, session=session
            )
        assert facts is not None
        initial_costs.append(
            budget.candidate_bytes + sum(len(ref.encode()) for ref in facts.refs)
        )
    limit = sum(initial_costs) + len(target.encode()) + 1
    assert all(cost + len(target.encode()) <= limit for cost in initial_costs)
    assert sum(initial_costs) + 2 * len(target.encode()) > limit
    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_BYTES", limit)
    kwargs = dict(
        settings=Settings(), session=session, storage=storage, image_publisher=publisher
    )
    selection = SandboxSelection(provider="docker")
    for task in tasks:
        [result] = await sandbox.resolve_run_group_sandboxes(
            selection, tasks=[task], **kwargs
        )
        assert isinstance(result, sandbox.ImagePublishPending)
        assert result.environment_kwargs["images"][task.org + ":1"] == target
    publisher.reset_mock()
    with pytest.raises(JobSubmissionRefused, match="group image reference byte budget"):
        await sandbox.resolve_run_group_sandboxes(selection, tasks=tasks, **kwargs)
    publisher.assert_not_awaited()


async def test_docker_image_discovery_fits_one_scan_budget(tmp_path, monkeypatch):
    """A valid Docker task is charged once for pinned and mutable dependencies."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings
    from ge_core.harbor import image_sources

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    (root / "task.toml").write_text(TASK_TOML + '[environment]\ndocker_image="env:1"\n')
    pinned = "registry.example/org/base@sha256:" + "a" * 64
    digest_only = "sha256:" + "b" * 64
    (root / "tests/Dockerfile").write_text(
        f"FROM alpha:1\nFROM {pinned}\nFROM {digest_only}\n"
    )
    with image_sources.image_work_budget() as budget:
        all_refs = inspect_image_references(root, include_pinned=True)
    assert all_refs == ("env:1", "alpha:1", pinned, digest_only)
    monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", budget.work)
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    binding = AsyncMock(return_value=({}, [], set()))
    monkeypatch.setattr(sandbox, "registry_image_bindings", binding)
    _, kwargs = await sandbox.resolve_sandbox(
        SandboxSelection(provider="docker"),
        settings=Settings(),
        storage=storage,
        task=task,
        session=AsyncMock(),
    )
    assert binding.await_args.args[1] == ["env:1", "alpha:1", digest_only]
    assert kwargs["images"] == {pinned: pinned}


async def test_gcp_unindexed_runtime_fits_one_reference_scan(tmp_path, monkeypatch):
    """A newly indexed GCP task reuses its discovered image references."""
    from ge_api.services import sandbox
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.harbor import image_sources

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    (root / "task.toml").write_text(TASK_TOML + '[environment]\ndocker_image="env:1"\n')
    (root / "tests/Dockerfile").write_text("FROM alpha:1\n")
    with image_sources.image_work_budget() as budget:
        assert inspect_image_references(root) == ("env:1", "alpha:1")
    monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", budget.work)
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    facts = await sandbox._group_facts(task, storage)
    assert facts.refs == ["env:1", "alpha:1"]
    assert facts.runtime == ("shared", False, ["env:1", "alpha:1"])


async def test_group_facts_write_the_task_row_on_the_event_loop(tmp_path):
    """Review (headless, 2026-11-10): runtime facts parse in a worker thread, but a
    session-bound task row is written only from the event loop's thread."""
    import threading

    from ge_api.services import sandbox
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    (root / "task.toml").write_text(TASK_TOML + '[environment]\ndocker_image="env:1"\n')
    (root / "tests/Dockerfile").write_text("FROM alpha:1\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    writers: list[int] = []

    class Row(SimpleNamespace):
        """A task row that records the thread writing each runtime field."""

        def __setattr__(self, name: str, value: object) -> None:
            """Record the writer's thread, then store the value."""
            if name.startswith("runtime_"):
                writers.append(threading.get_ident())
            super().__setattr__(name, value)

    task = Row(task_id=None, org="example", archive_digest=digest)
    for field in (
        "verifier_environment_mode",
        "has_explicit_steps",
        "image_references",
    ):
        object.__setattr__(task, f"runtime_{field}", None)
    object.__setattr__(task, "runtime_image_policy", None)
    facts = await sandbox._group_facts(task, storage)
    assert facts.runtime == ("shared", False, ["env:1", "alpha:1"])
    assert writers and set(writers) == {threading.get_ident()}


async def test_gcp_source_facts_do_not_retain_the_admission_view(tmp_path, monkeypatch):
    """Source metadata is inspected once and retained without its task tree."""
    from ge_api.services import sandbox, task_runtime
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.models.review import ReviewState

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n'
        '[metadata.ge.build_network]\nmode="none"\n'
        "[metadata.ge.source_images]\n"
        '"alpine:3.22"="docker.io/library/alpine@sha256:' + "a" * 64 + '"\n'
        "[environment]\n"
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(
        task_id=None, org="example", archive_digest=digest, state=ReviewState.ACCEPTED
    )
    original = sandbox.inspect_image_sources
    calls = []

    def inspect(view):
        """Record each actual source inspection."""
        calls.append(1)
        return original(view)

    monkeypatch.setattr(sandbox, "inspect_image_sources", inspect)
    monkeypatch.setattr(task_runtime, "inspect_image_sources", inspect)
    facts = await sandbox._group_facts(task, storage)
    assert calls == [1]
    assert facts.source_build is True and "alpine:3.22" in facts.source_refs
    assert facts.runtime == ("shared", False, [])
    assert not hasattr(facts, "sources")


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
async def test_group_candidate_bytes_refuse_before_any_mapping_or_publish(
    tmp_path, monkeypatch, provider
):
    """Repeated image candidates exceed the group cap before any mapping or publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings
    from ge_core.harbor.image_sources import image_work_budget

    storage = LocalFileStorage(tmp_path / "cas")
    tasks = []
    for name in ("first", "other"):
        root = tmp_path / name
        (root / "tests").mkdir(parents=True)
        (root / "task.toml").write_text(
            TASK_TOML + f'[environment]\ndocker_image="{name}:1"\n'
        )
        (root / "tests/Dockerfile").write_text("FROM repeated:1\n" * 64)
        digest = (await storage.put_dir_layered(root)).digest
        tasks.append(
            SimpleNamespace(
                task_id=None,
                org=name,
                archive_digest=digest,
                runtime_verifier_environment_mode="shared",
                runtime_has_explicit_steps=False,
                runtime_image_references=[f"{name}:1", "repeated:1"],
            )
        )
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])

    async def bindings(_session, refs, **_kwargs):
        """Leave exactly the requested mutable references unmapped."""
        return {}, list(refs), set()

    async def mapping(_session, refs):
        """Leave exactly the requested group references unmapped."""
        return {}, list(refs)

    binding = AsyncMock(side_effect=bindings)
    image_map = AsyncMock(side_effect=mapping)
    publisher = AsyncMock(return_value=("workflow", "run"))
    monkeypatch.setattr(sandbox, "registry_image_bindings", binding)
    monkeypatch.setattr(sandbox, "registry_image_map", image_map)
    candidate_bytes, retained_bytes = [], []
    for task in tasks:
        with image_work_budget() as budget:
            if provider == "docker":
                facts = await sandbox._docker_task_facts(
                    task, storage=storage, session=AsyncMock()
                )
                assert facts is not None
                refs = (*facts.refs, *facts.pinned)
            else:
                facts = await sandbox._group_facts(task, storage)
                refs = tuple(facts.refs)
        candidate_bytes.append(budget.candidate_bytes)
        retained_bytes.append(sum(len(ref.encode("utf-8")) for ref in refs))
        assert len(refs) == 2
    limit = max(c + r for c, r in zip(candidate_bytes, retained_bytes, strict=True)) + 1
    assert sum(retained_bytes) < limit < sum(candidate_bytes)
    assert all(
        c + r <= limit for c, r in zip(candidate_bytes, retained_bytes, strict=True)
    )
    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_BYTES", limit)
    kwargs = dict(
        settings=Settings(),
        session=AsyncMock(),
        storage=storage,
        image_publisher=publisher,
    )
    selection = SandboxSelection(provider=provider)
    for task in tasks:
        [result] = await sandbox.resolve_run_group_sandboxes(
            selection, tasks=[task], **kwargs
        )
        assert isinstance(result, sandbox.ImagePublishPending)
    binding.reset_mock()
    image_map.reset_mock()
    publisher.reset_mock()
    with pytest.raises(JobSubmissionRefused, match="group image reference byte budget"):
        await sandbox.resolve_run_group_sandboxes(selection, tasks=tasks, **kwargs)
    binding.assert_not_awaited()
    image_map.assert_not_awaited()
    publisher.assert_not_awaited()


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize(
    "recipe", ["environment/Dockerfile", "environment/side/custom.recipe"]
)
async def test_oversized_admission_recipe_is_a_submission_refusal(
    monkeypatch, tmp_path: Path, provider: str, group: bool, recipe: str
) -> None:
    """An actual over-cap task file is refused by both lanes before it is read."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    root = tmp_path / "bundle"
    (root / "environment" / "side").mkdir(parents=True)
    (root / "task.toml").write_text(TASK_TOML + "[environment]\n")
    if recipe.endswith("custom.recipe"):
        (root / "environment" / "docker-compose.yaml").write_text(
            "services:\n  side:\n"
            "    build: {context: ./side, dockerfile: custom.recipe}\n"
        )
    (root / recipe).write_bytes(b"FROM base:1\n" + b"#" * SMALL_OBJECT_BYTES)
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="fixture", archive_digest=digest)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_kw: []
    )
    selection = SandboxSelection(provider=provider)
    session = AsyncMock()
    with pytest.raises(JobSubmissionRefused, match=recipe + ".*2097152"):
        if group:
            await resolve_run_group_sandboxes(
                selection,
                settings=Settings(),
                tasks=[task],
                session=session,
                storage=storage,
            )
        else:
            await resolve_sandbox(
                selection,
                settings=Settings(),
                task=task,
                session=session,
                storage=storage,
            )


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
async def test_group_image_budget_refuses_before_mapping_or_publish(
    monkeypatch, tmp_path, provider
):
    """Check that group image budget refuses before mapping or publish."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        TASK_TOML + '[environment]\ndocker_image="test:1"\n'
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.MAX_GROUP_IMAGE_WORK", 0)
    mapping = AsyncMock(return_value=({}, ["test:1"]))
    publisher = AsyncMock(return_value=("workflow", "run"))
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapping)
    monkeypatch.setattr(
        "ge_api.services.sandbox.registry_image_bindings",
        AsyncMock(return_value=({}, ["test:1"], set())),
    )
    with pytest.raises(JobSubmissionRefused, match="group image.*budget"):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider=provider),
            settings=Settings(),
            tasks=[task],
            session=AsyncMock(),
            storage=storage,
            image_publisher=publisher,
        )
    mapping.assert_not_awaited()
    publisher.assert_not_awaited()


async def test_gcp_group_drains_each_admission_batch_before_starting_next(monkeypatch):
    """Do not retain a seventeenth inspection while the first batch is pending."""
    import asyncio

    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_core.config import Settings

    releases = [asyncio.Event() for _ in range(17)]
    first_batch_started = asyncio.Event()
    first_finished = asyncio.Event()
    last_started = asyncio.Event()
    started = []
    gather_sizes = []
    original_gather = asyncio.gather

    def gather(*awaitables, **kwargs):
        """Record the resolver's actual gather batch sizes."""
        gather_sizes.append(len(awaitables))
        return original_gather(*awaitables, **kwargs)

    async def inspect(task, *_args, **_kwargs):
        """Hold each inspection until its own release event is set."""
        index = task.index
        started.append(index)
        if len(started) == 16:
            first_batch_started.set()
        if index == 16:
            last_started.set()
        await releases[index].wait()
        if index == 0:
            first_finished.set()
        return sandbox._GroupFacts(False, None, [], (None, None, None), {}, [])

    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    monkeypatch.setattr(sandbox, "_group_facts", inspect)
    monkeypatch.setattr(sandbox.asyncio, "gather", gather)
    tasks = [
        SimpleNamespace(index=n, task_id=None, org="x", archive_digest=f"sha256:{n}")
        for n in range(17)
    ]
    pending = asyncio.create_task(
        sandbox.resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch"),
            settings=Settings(),
            tasks=tasks,
            session=AsyncMock(),
            storage=object(),
        )
    )
    try:
        await asyncio.wait_for(first_batch_started.wait(), timeout=5)
        releases[0].set()
        await asyncio.wait_for(first_finished.wait(), timeout=5)
        # Let the freed semaphore slot and gather callbacks run before checking.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not last_started.is_set()
        assert gather_sizes == [16]
        for event in releases[1:16]:
            event.set()
        await asyncio.wait_for(last_started.wait(), timeout=5)
        assert gather_sizes == [16, 1]
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending


def test_group_reference_limits_charge_before_adding(monkeypatch):
    """Check that group reference limits charge before adding."""
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused

    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_REFS", 2)
    budget = sandbox._GroupImageBudget()
    budget.charge(1, ["a", "b"])
    with pytest.raises(JobSubmissionRefused, match="count budget"):
        budget.charge(1, ["c"])
    assert budget.refs == {"a", "b"}

    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_BYTES", 2)
    budget = sandbox._GroupImageBudget()
    with pytest.raises(JobSubmissionRefused, match="byte budget"):
        budget.charge(1, ["ab", "c"])
    assert budget.refs == {"ab"}


def test_image_admission_module_does_not_import_sandbox():
    """The accounting module can load without its orchestration module."""
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import ge_api.services.sandbox_image_admission; "
            "assert 'ge_api.services.sandbox' not in sys.modules",
        ],
        check=True,
    )


async def test_group_unique_budget_counts_recipe_frontends(monkeypatch):
    """Charge source frontends before retaining group facts."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.config import Settings

    async def facts(task, *_args, **_kwargs):
        """Return one distinct frontend per task."""
        return sandbox._GroupFacts(
            True, None, [], (None, None, None), {}, [], 1, 0, (task.org,)
        )

    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    monkeypatch.setattr(sandbox, "_group_facts", facts)
    monkeypatch.setattr(sandbox, "MAX_GROUP_IMAGE_REFS", 1)
    tasks = [
        SimpleNamespace(task_id=None, org=ref, archive_digest=ref)
        for ref in ("frontend-one:1", "frontend-two:1")
    ]
    with pytest.raises(JobSubmissionRefused, match="count budget"):
        await sandbox.resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch"),
            settings=Settings(),
            tasks=tasks,
            session=AsyncMock(),
            storage=object(),
        )


async def test_runtime_index_does_not_swallow_reference_budget(monkeypatch, tmp_path):
    """Check that runtime index does not swallow reference budget."""
    from ge_api.services.sandbox import _retain_runtime
    from ge_core.harbor.image_sources import ImageReferenceBudgetError

    def refuse(_root, *, references=None):
        """Simulate an image dependency budget refusal."""
        raise ImageReferenceBudgetError("image dependency work budget exceeded")

    monkeypatch.setattr("ge_api.services.sandbox.inspect_task_runtime", refuse)
    with pytest.raises(ImageReferenceBudgetError, match="work budget"):
        await _retain_runtime(SimpleNamespace(org="example"), tmp_path)


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
@pytest.mark.parametrize("group", [False, True])
async def test_on_demand_source_budget_refused_before_mapping(
    tmp_path, monkeypatch, provider, group
):
    """Over-budget source inspection refuses each submit path before publication."""
    from ge_api.schemas import SandboxSelection
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings
    from ge_core.harbor import image_sources
    from ge_core.models.review import ReviewState

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        TASK_TOML + '[metadata.ge]\nimage_policy="on_demand"\n'
        '[environment]\ndocker_image="task:1"\n'
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(
        task_id=None, org="example", archive_digest=digest, state=ReviewState.ACCEPTED
    )
    monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", 1)
    monkeypatch.setattr(sandbox, "preflight_reasons", lambda *_a, **_k: [])
    mapping, binding, publisher = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(sandbox, "registry_image_map", mapping)
    monkeypatch.setattr(sandbox, "registry_image_bindings", binding)
    kwargs = dict(
        settings=Settings(),
        storage=storage,
        session=AsyncMock(),
        image_publisher=publisher,
    )
    with pytest.raises(JobSubmissionRefused, match="budget exceeded"):
        if group:
            await sandbox.resolve_run_group_sandboxes(
                SandboxSelection(provider=provider), tasks=[task], **kwargs
            )
        else:
            await sandbox.resolve_sandbox(
                SandboxSelection(provider=provider), task=task, **kwargs
            )
    mapping.assert_not_awaited()
    binding.assert_not_awaited()
    publisher.assert_not_awaited()


async def test_group_budget_holds_on_demand_tasks_with_long_recipe_checks(tmp_path):
    """Admitted on-demand tasks charge real work to one group past the old bound."""
    from ge_api.services import sandbox
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.models.review import ReviewState

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n'
        '[metadata.ge.build_network]\nmode="none"\n'
        "[metadata.ge.source_images]\n"
        '"alpine:3.22"="docker.io/library/alpine@sha256:' + "a" * 64 + '"\n'
        "[environment]\n"
    )
    checks = "grep -q '^ok=1$' /tests/level.txt; " * 10_000
    (root / "environment/Dockerfile").write_text(
        f"FROM alpine:3.22\nRUN set -eux; {checks}true\n"
    )
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(
        task_id=None, org="example", archive_digest=digest, state=ReviewState.ACCEPTED
    )
    facts = await sandbox._group_facts(task, storage)
    assert facts.image_work > 65_536
    budget = sandbox._GroupImageBudget()
    charged = 0
    # The measured 51-task Multi-step SWE group (350,269 units) must be admitted.
    while charged < 350_269:
        budget.charge_candidates(facts.image_bytes)
        budget.charge(facts.image_work, facts.source_refs)
        charged += facts.image_work
    with pytest.raises(JobSubmissionRefused, match="analysis work budget"):
        for _ in range(20):
            budget.charge(facts.image_work, facts.source_refs)
