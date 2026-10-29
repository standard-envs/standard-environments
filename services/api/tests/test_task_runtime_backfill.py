"""Offline promotion of task runtime requirements."""

from __future__ import annotations

import hashlib

import pytest

from ge_api.db.tables import Task
from ge_api.services.task_runtime import inspect_task_runtime_files
from ge_api.services.task_runtime_backfill import (
    backfill_task_runtime,
    facts_from_storage,
)
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _storage(payloads: dict[str, bytes]):
    """A CAS stub serving the backfill's reads from *payloads*, keyed by digest."""

    class Storage:
        """The two CAS reads the backfill makes."""

        async def get_prefix(self, digest, max_bytes):
            """The first *max_bytes* of the object under *digest*."""
            return payloads[digest][:max_bytes]

        async def get_bytes(self, digest):
            """The whole object under *digest*."""
            return payloads[digest]

    return Storage()


async def test_backfill_reads_each_bundle_and_promotes_runtime_facts(
    session, users
) -> None:
    """Backfill reads each bundle and promotes runtime facts."""
    task_toml = (
        b'[task]\nname = "example/task"\n'
        b'[environment]\ndocker_image = "example:latest"\n'
        b'[verifier]\nenvironment_mode = "separate"\n'
        b'[verifier.environment]\ndocker_image = "grader:latest"\n'
    )
    dockerfile = b"FROM verifier:latest\n"
    compose = b"services:\n  sql-tools:\n    image: sql-tools:latest\n"
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            ),
            LayerEntry(
                path="tests/Dockerfile",
                digest=digest_bytes(dockerfile),
                size=len(dockerfile),
            ),
            LayerEntry(
                path="environment/docker-compose.yaml",
                digest=digest_bytes(compose),
                size=len(compose),
            ),
        ]
    )
    # Production stores a manifest under its own content address.
    archive_digest = digest_bytes(manifest)
    payloads = {
        archive_digest: manifest,
        digest_bytes(task_toml): task_toml,
        digest_bytes(dockerfile): dockerfile,
        digest_bytes(compose): compose,
    }

    task = Task(
        org="example",
        name="task",
        version=1,
        digest=_digest("task"),
        archive_digest=archive_digest,
        contributor_id="dev-admin",
        title="Task",
    )
    session.add(task)
    await session.flush()

    report = await backfill_task_runtime(session, _storage(payloads))

    assert report.updated == 1
    assert report.failures == []
    assert task.runtime_verifier_environment_mode == "separate"
    assert task.runtime_has_explicit_steps is False
    # `grader:latest` is pulled, so the tests/Dockerfile it replaces is never built.
    assert task.runtime_image_references == [
        "example:latest",
        "grader:latest",
        "sql-tools:latest",
    ]

    # An indexed task is skipped by default and re-inspected only under force.
    task.runtime_image_references = ["example:latest"]
    await session.flush()
    assert (await backfill_task_runtime(session, _storage(payloads))).updated == 0
    forced = await backfill_task_runtime(session, _storage(payloads), force=True)
    assert forced.updated == 1
    assert task.runtime_image_references[-1] == "sql-tools:latest"


async def test_force_backfill_adds_a_compose_build_base(session, users) -> None:
    """A task indexed before compose `build:` bases counted gains the collector's."""
    task_toml = b'[task]\nname = "apex/task"\n[environment]\ndocker_image = "env:1"\n'
    compose = (
        b"services:\n  collector:\n    build:\n"
        b"      context: ${CONTEXT_DIR}/collector\n      dockerfile: Dockerfile\n"
    )
    dockerfile = b"FROM apex-swe-collector:0.1.0\nCOPY grade.py /g.py\n"
    files = {
        "task.toml": task_toml,
        "environment/docker-compose.yaml": compose,
        "environment/collector/Dockerfile": dockerfile,
    }
    manifest = encode_layer_manifest(
        [
            LayerEntry(path=path, digest=digest_bytes(data), size=len(data))
            for path, data in files.items()
        ]
    )
    archive_digest = digest_bytes(manifest)
    payloads = {
        archive_digest: manifest,
        **{digest_bytes(d): d for d in files.values()},
    }

    task = Task(
        org="apex",
        name="task",
        version=1,
        digest=_digest("apex-task"),
        archive_digest=archive_digest,
        contributor_id="dev-admin",
        title="Task",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=False,
        runtime_image_references=["env:1"],
    )
    session.add(task)
    await session.flush()

    forced = await backfill_task_runtime(session, _storage(payloads), force=True)

    assert forced.failures == []
    assert task.runtime_image_references == ["env:1", "apex-swe-collector:0.1.0"]


async def test_legacy_tarball_is_refused_by_name_without_a_read() -> None:
    import pytest

    from ge_core.bundle import LegacyTarballBundle

    archive_digest = _digest("legacy-archive")

    class Storage:
        async def get_prefix(self, digest, max_bytes):
            assert (digest, max_bytes) == (archive_digest, 1)
            return b"\x1f"

        async def get_bytes(self, _digest):
            raise AssertionError("legacy archive was read")

    with pytest.raises(LegacyTarballBundle, match="restore-layered"):
        await facts_from_storage(Storage(), archive_digest)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("role", ["environment", "tests", "steps/check/tests"])
async def test_only_executed_compose_images_are_inventoried(tmp_path, stored, role):
    """Ignore .yml service images while retaining the executed .yaml images."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    directory = root / role
    directory.mkdir(parents=True)
    (root / "task.toml").write_text(
        '[environment]\ndocker_image = "agent:1"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
        '[verifier.environment]\ndocker_image = "judge:1"\n'
        '[[steps]]\nname = "check"\n'
    )
    (directory / "docker-compose.yaml").write_text(
        "services:\n  active: {image: active:1}\n"
    )
    (directory / "docker-compose.yml").write_text(
        "services:\n  inactive: {image: inactive:1}\n"
    )
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        runtime, _ = await facts_from_storage(storage, archive)
        actual = runtime.image_references
    else:
        actual = inspect_image_references(root)
    assert actual == ("agent:1", "judge:1", "active:1")


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
async def test_compose_shared_recipe_is_read_and_analyzed_once_per_options(
    tmp_path, monkeypatch, stored
):
    """Repeated services share recipe reads, closure analysis and fallback scans."""
    from pathlib import Path

    from ge_api.services import task_runtime
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view
    from ge_core.task_tree import ManifestPath

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text("[environment]\n")
    (root / "environment/Dockerfile").write_text(
        "ARG BASE=default:1\nFROM $BASE AS base\n"
        "FROM base AS selected\nCOPY --from=copy:1 /x /x\n"
        "FROM inactive:1 AS unused\n"
    )
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n"
        "  main: {build: {context: ., args: {BASE: first:1}, target: selected}}\n"
        "  same: {build: {context: ., args: {BASE: first:1}, target: selected}}\n"
        "  other: {build: {context: ., args: {BASE: second:1}, target: selected}}\n"
        "  short: {build: {context: ., args: {BASE: first:1}, target: base}}\n"
        "  fallback1: {build: {context: ., args: [BASE]}}\n"
        "  fallback2: {build: {context: ., args: [BASE]}}\n"
    )
    storage = LocalFileStorage(tmp_path / "objects")
    archive = (await storage.put_dir_layered(root)).digest

    def verify(view):
        """Check ordered references and actual read/analysis counts."""
        reads, analyses, fallbacks = [], [], []
        path_read = Path.read_text
        manifest_read = ManifestPath.read_text
        dependencies = task_runtime.dockerfile_dependencies
        from_instructions = task_runtime._from_instructions

        def read_path(path, *args, **kwargs):
            """Count local reads of the shared recipe."""
            if path.name == "Dockerfile":
                reads.append(path)
            return path_read(path, *args, **kwargs)

        def read_manifest(path, *args, **kwargs):
            """Count layered reads of the shared recipe."""
            if path.name == "Dockerfile":
                reads.append(path)
            return manifest_read(path, *args, **kwargs)

        def analyze(*args, **kwargs):
            """Count canonical dependency analyses."""
            analyses.append((args[1], kwargs.get("target")))
            return dependencies(*args, **kwargs)

        def fallback(text):
            """Count legacy fallback scans."""
            fallbacks.append(text)
            return from_instructions(text)

        with monkeypatch.context() as patcher:
            patcher.setattr(Path, "read_text", read_path)
            patcher.setattr(ManifestPath, "read_text", read_manifest)
            patcher.setattr(task_runtime, "dockerfile_dependencies", analyze)
            patcher.setattr(task_runtime, "_from_instructions", fallback)
            references = task_runtime.inspect_task_runtime(view).image_references
        assert references == ("first:1", "copy:1", "second:1", "inactive:1")
        assert (len(reads), len(analyses), len(fallbacks)) == (1, 4, 0)

    if stored:
        async with admission_view(storage, archive) as view:
            verify(view)
    else:
        verify(root)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize(
    "role", ["environment", "steps/check/tests"], ids=["root", "step"]
)
async def test_compose_profiles_are_refused_for_ordinary_tasks(tmp_path, stored, role):
    """The existing Compose safety contract rejects profiles in both views."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view
    from ge_core.harbor.compose_networks import validate_compose_networks

    root = tmp_path / "task"
    directory = root / role
    directory.mkdir(parents=True)
    (root / "task.toml").write_text(
        '[environment]\n[verifier]\nenvironment_mode = "separate"\n'
        '[[steps]]\nname = "check"\n'
    )
    (directory / "docker-compose.yaml").write_text(
        "services:\n  side: {image: side:1, profiles: [debug]}\n"
    )

    def verify(view):
        """Apply the same host-control validation used during admission."""
        with pytest.raises(ValueError, match="profiles.*not permitted"):
            validate_compose_networks(view / role / "docker-compose.yaml")

    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        async with admission_view(storage, archive) as view:
            verify(view)
    else:
        verify(root)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
async def test_compose_list_form_build_args_index_root_and_step(tmp_path, stored):
    """Explicit list-form args resolve recipe bases in both stored and local views."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "steps/check/tests").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[environment]\n[verifier]\nenvironment_mode = "separate"\n'
        '[[steps]]\nname = "check"\n'
    )
    for role, base in (
        ("environment", "root-base:1"),
        ("steps/check/tests", "step-base:1"),
    ):
        directory = root / role
        (directory / "recipe").write_text("ARG BASE=default:1\nFROM ${BASE}\n")
        (directory / "docker-compose.yaml").write_text(
            "services:\n  main:\n    build:\n      context: .\n"
            f"      dockerfile: recipe\n      args: ['BASE={base}']\n"
        )

    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        runtime, _ = await facts_from_storage(storage, archive)
        actual = runtime.image_references
    else:
        actual = inspect_image_references(root)
    assert actual == ("root-base:1", "step-base:1")


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("entrypoint", ["runtime", "references"])
async def test_compose_inventory_reads_and_parses_each_file_once(
    tmp_path, monkeypatch, stored, entrypoint
) -> None:
    """An image and build in one Compose document share its read and parse."""
    from pathlib import Path

    import yaml

    from ge_api.services.task_runtime import (
        inspect_image_references,
        inspect_task_runtime,
    )
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view
    from ge_core.task_tree import ManifestPath

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[environment]\ndocker_image = "agent:1"\n')
    compose = (
        "services:\n  side:\n    image: side:1\n"
        "    build: {context: ., dockerfile: side.recipe}\n"
    )
    (root / "environment/docker-compose.yaml").write_text(compose)
    (root / "environment/side.recipe").write_text("FROM base:1\n")
    storage = LocalFileStorage(tmp_path / "objects")
    archive = (await storage.put_dir_layered(root)).digest

    def verify(view):
        """Count Compose reads and parsing within one inspection."""
        reads = []
        parses = []
        original_path_read = Path.read_text
        original_manifest_read = ManifestPath.read_text
        original_parse = yaml.load

        def path_read(path, *args, **kwargs):
            """Count local Compose reads."""
            if path.name == "docker-compose.yaml":
                reads.append(path)
            return original_path_read(path, *args, **kwargs)

        def manifest_read(path, *args, **kwargs):
            """Count layered Compose reads."""
            if path.name == "docker-compose.yaml":
                reads.append(path)
            return original_manifest_read(path, *args, **kwargs)

        def parse(text, *args, **kwargs):
            """Count parses of the test document."""
            if text == compose:
                parses.append(text)
            return original_parse(text, *args, **kwargs)

        with monkeypatch.context() as patcher:
            patcher.setattr(Path, "read_text", path_read)
            patcher.setattr(ManifestPath, "read_text", manifest_read)
            patcher.setattr(yaml, "load", parse)
            result = (
                inspect_task_runtime(view).image_references
                if entrypoint == "runtime"
                else inspect_image_references(view)
            )
        assert set(result) == {"agent:1", "side:1", "base:1"}
        assert (len(reads), len(parses)) == (1, 1)

    if stored:
        async with admission_view(storage, archive) as view:
            verify(view)
    else:
        verify(root)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("role", ["environment", "tests", "steps/check/tests"])
async def test_compose_build_targets_only_require_reachable_bases(
    tmp_path, stored, role
) -> None:
    """Each service's build arguments and target select its own stage closure."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        '[environment]\ndocker_image = "agent:1"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
        '[verifier.environment]\ndocker_image = "judge:1"\n'
        '[[steps]]\nname = "check"\n'
    )
    directory = root / role
    directory.mkdir(parents=True)
    (directory / "recipe").write_text(
        "ARG BASE=unused-default:1\nFROM $BASE AS base\n"
        "FROM base AS selected\nCOPY --from=copy-source:1 /a /a\n"
        "FROM inactive:1 AS unused\n"
    )
    (directory / "docker-compose.yaml").write_text(
        "services:\n  one:\n    build:\n      context: .\n"
        "      dockerfile: recipe\n      args: {BASE: first:1}\n"
        "      target: selected\n"
        "  two:\n    build:\n      context: .\n"
        "      dockerfile: recipe\n      args: {BASE: second:1}\n      target: base\n"
    )
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        runtime, _ = await facts_from_storage(storage, archive)
        actual = runtime.image_references
    else:
        actual = inspect_image_references(root)
    assert set(actual) == {"agent:1", "judge:1", "first:1", "second:1", "copy-source:1"}


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
async def test_compose_main_target_replaces_implicit_dockerfile_build(
    tmp_path, stored
) -> None:
    """A Compose main target also applies to the role's default Dockerfile."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text("[environment]\n")
    (root / "environment/Dockerfile").write_text(
        "FROM wanted:1 AS selected\nFROM inactive:1 AS unused\n"
    )
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., target: selected}\n"
    )
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        runtime, _ = await facts_from_storage(storage, archive)
        actual = runtime.image_references
    else:
        actual = inspect_image_references(root)
    assert actual == ("wanted:1",)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
async def test_compose_sidecar_build_bases_are_discovered_from_stored_bundle(
    tmp_path,
    stored,
) -> None:
    """A prebuilt main does not suppress other services' Dockerfile bases."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    root.mkdir()
    (root / "task.toml").write_text(
        '[environment]\ndocker_image = "main:1"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
        '[verifier.environment]\ndocker_image = "judge:1"\n'
        '[[steps]]\nname = "check"\n'
    )
    for role, base in (
        ("environment", "collector:1"),
        ("tests", "helper:1"),
        ("steps/check/tests", "step-helper:1"),
    ):
        directory = root / role
        (directory / "side").mkdir(parents=True)
        (directory / "Dockerfile").write_text("FROM ignored-main:1\n")
        (directory / "side" / "base.Dockerfile").write_text(
            f"FROM {base} AS base\nFROM base\n"
        )
        (directory / "docker-compose.yaml").write_text(
            "services:\n  main: {build: .}\n"
            "  side: {build: {context: '${CONTEXT_DIR}/side', "
            "dockerfile: base.Dockerfile}}\n"
            + ("  cache: {image: step-cache:1}\n" if role.startswith("steps/") else "")
        )

    expected = (
        "main:1",
        "judge:1",
        "helper:1",
        "collector:1",
        "step-helper:1",
        "step-cache:1",
    )
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        runtime, _ = await facts_from_storage(storage, archive)
        actual = runtime.image_references
    else:
        actual = inspect_image_references(root)
    assert actual == expected


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("role", ["environment", "tests"], ids=["agent", "verifier"])
@pytest.mark.parametrize(
    "invalid", ["true", "7", '["bad:1"]'], ids=["bool", "number", "array"]
)
async def test_nonstring_prebuilt_image_does_not_hide_compose_main(
    tmp_path, stored, role, invalid
) -> None:
    """Parseable non-string image values do not hide a role's build recipe."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "task"
    root.mkdir()
    agent_image = invalid if role == "environment" else '"agent:1"'
    judge_image = invalid if role == "tests" else '"judge:1"'
    (root / "task.toml").write_text(
        f"[environment]\ndocker_image = {agent_image}\n"
        '[verifier]\nenvironment_mode = "separate"\n'
        f"[verifier.environment]\ndocker_image = {judge_image}\n"
        '[[steps]]\nname = "check"\n'
    )
    roles = [role, "steps/check/tests"] if role == "tests" else [role]
    for index, name in enumerate(roles):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "docker-compose.yaml").write_text(
            "services:\n  main: {build: {context: ., dockerfile: main.recipe}}\n"
        )
        (directory / "main.recipe").write_text(f"FROM expected-base-{index}:1\n")

    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        runtime, _ = await facts_from_storage(storage, archive)
        actual = runtime.image_references
    else:
        actual = inspect_image_references(root)
    assert all(f"expected-base-{index}:1" in actual for index in range(len(roles)))


def test_compose_build_discovery_does_not_read_outside_its_role(tmp_path) -> None:
    """Neither traversal nor a symlink can make discovery read a host Dockerfile."""
    from ge_api.services.task_runtime import inspect_image_references

    (tmp_path / "task.toml").write_text('[environment]\ndocker_image = "main:1"\n')
    directory = tmp_path / "environment"
    directory.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Dockerfile").write_text("FROM secret:1\n")
    (directory / "link").symlink_to(outside, target_is_directory=True)
    (directory / "docker-compose.yaml").write_text(
        "services:\n  one: {build: ../outside}\n  two: {build: ./link}\n"
    )
    assert inspect_image_references(tmp_path) == ("main:1",)


def test_unknown_verifier_mode_indexes_as_ineligible_shared_mode() -> None:
    runtime = inspect_task_runtime_files(
        '[verifier]\nenvironment_mode = "future-mode"\n',
        {},
    )

    assert runtime.verifier_environment_mode == "shared"


async def test_forced_backfill_pages_past_already_indexed_tasks(session, users) -> None:
    """`--force` drops the missing-metadata filter, so a bounded run must page on
    the task-id cursor rather than re-select the same earliest tasks forever."""
    from uuid import UUID

    task_toml = (
        b'[task]\nname = "example/paged"\n[verifier]\nenvironment_mode = "shared"\n'
    )
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            )
        ]
    )
    archive = digest_bytes(manifest)
    payloads = {archive: manifest, digest_bytes(task_toml): task_toml}

    ids = [UUID(int=1), UUID(int=2), UUID(int=3)]
    for i, tid in enumerate(ids):
        session.add(
            Task(
                task_id=tid,
                org="example",
                name=f"paged-{i}",
                version=1,
                digest=_digest(f"paged-{i}"),
                archive_digest=archive,
                contributor_id="dev-admin",
                title="Paged",
                runtime_verifier_environment_mode="shared",
                runtime_has_explicit_steps=False,
                runtime_image_references=["stale:latest"],
            )
        )
    await session.flush()

    first = await backfill_task_runtime(
        session, _storage(payloads), force=True, limit=2
    )
    assert first.updated == 2
    assert first.last_task_id == ids[1]
    assert first.page_exhausted is False

    second = await backfill_task_runtime(
        session,
        _storage(payloads),
        force=True,
        limit=2,
        after=first.last_task_id,
    )
    assert second.updated == 1
    assert second.last_task_id == ids[2]
    assert second.page_exhausted is True


async def test_deployment_force_promotes_pre_policy_indexed_source_task(
    session, users, tmp_path
) -> None:
    from ge_core.adapters.local_storage import LocalFileStorage

    root = tmp_path / "source"
    root.mkdir()
    (root / "environment").mkdir()
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n[metadata.ge.build_network]\nmode="none"\n'
        '[environment]\ndocker_image="task-local:1"\n'
    )
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    storage = LocalFileStorage(tmp_path / "objects")
    archive = (await storage.put_dir_layered(root)).digest
    task = Task(
        org="example",
        name="pre-policy-source",
        version=1,
        digest=_digest("pre-policy-source"),
        archive_digest=archive,
        contributor_id="dev-admin",
        title="Pre-policy source",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=False,
        runtime_image_references=["task-local:1", "alpine:3.22"],
        runtime_image_policy=None,
    )
    session.add(task)
    await session.flush()
    assert (await backfill_task_runtime(session, storage)).updated == 0
    report = await backfill_task_runtime(session, storage, force=True)
    assert report.updated == 1
    assert report.failures == []
    assert task.runtime_image_policy == "on_demand"
    assert task.runtime_image_references == []
    assert (await backfill_task_runtime(session, storage)).updated == 0


async def test_backfill_reads_the_case_key_as_the_indexer_does(session, users) -> None:
    """The backfill and the bundle indexer read `[metadata] case` with one rule, so a
    padded value pairs the same tasks whichever path indexed them."""
    task_toml = (
        b'[task]\nname = "example/case"\n[metadata]\ncase = " ge-d02 "\n'
        b'[environment]\ndocker_image = "example:latest"\n'
    )
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            )
        ]
    )
    payloads = {digest_bytes(manifest): manifest, digest_bytes(task_toml): task_toml}

    task = Task(
        org="example",
        name="case",
        version=1,
        digest=_digest("case"),
        archive_digest=digest_bytes(manifest),
        contributor_id="dev-admin",
        title="Case",
    )
    session.add(task)
    await session.flush()
    assert (await backfill_task_runtime(session, _storage(payloads))).updated == 1
    assert task.case_key == "ge-d02"


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("role", ["environment", "tests", "steps/check/tests"])
async def test_compose_value_tags_retain_executed_image_references(
    tmp_path, stored, role
) -> None:
    """Bounded reset/override parsing retains root and step images for pinning."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view

    root = tmp_path / "task"
    (root / role).mkdir(parents=True)
    (root / "task.toml").write_text(
        '[environment]\ndocker_image = "agent:1"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
        '[verifier.environment]\ndocker_image = "grader:1"\n'
        '[[steps]]\nname = "check"\n'
        '[steps.verifier]\nenvironment_mode = "separate"\n'
        '[steps.verifier.environment]\ndocker_image = "step-grader:1"\n'
    )
    (root / role / "docker-compose.yaml").write_text(
        "services:\n  side:\n    image: !override side:1\n    build: !reset null\n"
    )
    expected = {"agent:1", "grader:1", "step-grader:1", "side:1"}
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        archive = (await storage.put_dir_layered(root)).digest
        async with admission_view(storage, archive) as view:
            assert set(inspect_image_references(view)) == expected
    else:
        assert set(inspect_image_references(root)) == expected


def test_unset_compose_args_keep_dockerfile_default(tmp_path):
    """Check that unset compose args keep dockerfile default."""
    from ge_api.services.task_runtime import inspect_image_references

    root = tmp_path
    (root / "environment").mkdir()
    (root / "task.toml").write_text('[task]\nname="example/task"\n')
    (root / "environment" / "Dockerfile").write_text(
        "ARG BASE=default-base:1\nFROM ${BASE}\n"
    )
    compose = root / "environment" / "docker-compose.yaml"
    for args in ("[BASE]", "{BASE: null}"):
        compose.write_text(
            f"services:\n  main:\n    build:\n      context: .\n      args: {args}\n"
        )
        assert inspect_image_references(root) == ("default-base:1",)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
async def test_defaulted_context_dir_finds_built_sidecar_base(tmp_path, stored):
    """Discover recipes under Harbor's defaulted context placeholder."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view

    root = tmp_path / "task"
    (root / "environment/side").mkdir(parents=True)
    (root / "task.toml").write_text('[environment]\ndocker_image="main:1"\n')
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    build: '${CONTEXT_DIR:-.}/side'\n"
    )
    (root / "environment/side/Dockerfile").write_text("FROM side-base:1\n")
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        digest = (await storage.put_dir_layered(root)).digest
        async with admission_view(storage, digest) as view:
            assert inspect_image_references(view) == ("main:1", "side-base:1")
    else:
        assert inspect_image_references(root) == ("main:1", "side-base:1")


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("value", ["${EXTERNAL_BASE}", "${EXTERNAL_BASE:-default:1}"])
@pytest.mark.parametrize(
    "dockerfile",
    [
        "ARG BASE=default:1\nFROM $BASE\n",
        "ARG BASE\nARG A=$BASE\nFROM $A\n",
        "ARG BASE\nARG A=${BASE:-fallback:1}\nFROM $A\n",
        "ARG BASE\nFROM ${BASE:-fallback:1}\n",
    ],
)
async def test_reachable_interpolated_compose_build_arg_is_refused(
    tmp_path, monkeypatch, stored, value, dockerfile
):
    """Never invent the runtime environment for an image-selecting build arg."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view
    from ge_core.harbor.image_sources import ImageSourceError

    monkeypatch.setenv("EXTERNAL_BASE", "controller-must-not-be-used:1")
    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[task]\nname="example/task"\n')
    (root / "environment/Dockerfile").write_text(dockerfile)
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: .\n"
        f"      args: {{BASE: '{value}'}}\n"
    )
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        digest = (await storage.put_dir_layered(root)).digest
        async with admission_view(storage, digest) as view:
            with pytest.raises(ImageSourceError, match="interpolated"):
                inspect_image_references(view)
    else:
        with pytest.raises(ImageSourceError, match="interpolated"):
            inspect_image_references(root)


def test_unused_interpolated_compose_build_arg_does_not_refuse(tmp_path):
    """Allow dynamic args that do not select any reachable base image."""
    from ge_api.services.task_runtime import inspect_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text('[task]\nname="example/task"\n')
    (tmp_path / "environment/Dockerfile").write_text("FROM literal:1\n")
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: .\n"
        "      args: {UNUSED: '${EXTERNAL_VAR}'}\n"
    )
    assert inspect_image_references(tmp_path) == ("literal:1",)

    (tmp_path / "environment/Dockerfile").write_text(
        "ARG UNUSED\nFROM $UNUSED AS unselected\nFROM literal:1 AS final\n"
    )
    assert inspect_image_references(tmp_path) == ("literal:1",)


def test_compose_build_output_is_not_a_pull_reference(tmp_path):
    """Check that compose build output is not a pull reference."""
    from ge_api.services.task_runtime import inspect_image_references

    root = tmp_path
    (root / "environment").mkdir()
    (root / "task.toml").write_text('[task]\nname="example/task"\n')
    (root / "environment" / "Dockerfile").write_text("FROM actual-base:1\n")
    (root / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n    image: built-output:1\n"
    )
    assert inspect_image_references(root) == ("actual-base:1",)


def test_reference_budget_never_falls_back_after_overflow(monkeypatch):
    """Check that reference budget never falls back after overflow."""
    from ge_api.services.task_runtime import ComposeDockerfile, image_references
    from ge_core.harbor import image_sources

    monkeypatch.setattr(image_sources, "MAX_IMAGE_WORK", 3)
    recipe = ComposeDockerfile("FROM a\nFROM b\nFROM c\nFROM d\n", {}, None)
    with pytest.raises(image_sources.ImageReferenceBudgetError, match="work budget"):
        image_references({}, {"compose/environment/side": recipe})


def test_distinct_reference_budget_refuses_before_return(monkeypatch):
    """Check that distinct reference budget refuses before return."""
    import ge_api.services.task_runtime as runtime
    from ge_core.harbor.image_sources import ImageReferenceBudgetError

    monkeypatch.setattr(runtime, "MAX_IMAGE_REFS", 2)
    with pytest.raises(ImageReferenceBudgetError, match="count budget"):
        runtime.image_references(
            {}, {"environment": "FROM one\nFROM two\nFROM three\n"}
        )


@pytest.mark.parametrize("role", ["environment", "steps/check/tests"])
@pytest.mark.parametrize("prebuilt", [False, True])
def test_build_output_vs_prebuilt_pull_is_role_aware(tmp_path, role, prebuilt):
    """Check that build output vs prebuilt pull is role aware."""
    from ge_api.services.task_runtime import inspect_image_references

    (tmp_path / "task.toml").write_text(
        ("[environment]\n" + ('docker_image="agent:1"\n' if prebuilt else ""))
        + '[verifier]\nenvironment_mode="separate"\n'
        + (('[verifier.environment]\ndocker_image="verifier:1"\n') if prebuilt else "")
        + '[[steps]]\nname="check"\n'
    )
    directory = tmp_path / role
    directory.mkdir(parents=True)
    (directory / "Dockerfile").write_text("FROM base:1\n")
    (directory / "docker-compose.yaml").write_text(
        "services:\n  side:\n    build: .\n    image: output:1\n"
    )
    refs = set(inspect_image_references(tmp_path))
    assert ("output:1" in refs) == prebuilt
    assert "base:1" in refs
