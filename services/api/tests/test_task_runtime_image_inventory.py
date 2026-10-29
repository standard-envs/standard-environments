"""Image references discovered from runtime task inputs."""

from __future__ import annotations

import pytest

from ge_api.services.task_runtime_backfill import facts_from_storage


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
@pytest.mark.parametrize("role", ["environment", "tests", "steps/check/tests"])
async def test_prebuilt_default_recipe_is_never_read(
    tmp_path, monkeypatch, stored, role
):
    """An unused prebuilt-role Dockerfile is not opened during image inventory."""
    from pathlib import Path

    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    root = tmp_path / "task"
    (root / role).mkdir(parents=True)
    (root / "task.toml").write_text(
        '[environment]\ndocker_image="agent:1"\n'
        '[verifier]\nenvironment_mode="separate"\n'
        '[verifier.environment]\ndocker_image="judge:1"\n'
        '[[steps]]\nname="check"\n'
    )
    (root / role / "Dockerfile").write_bytes(b"#" * (SMALL_OBJECT_BYTES + 1))
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        digest = (await storage.put_dir_layered(root)).digest
        async with admission_view(storage, digest) as view:
            assert inspect_image_references(view) == ("agent:1", "judge:1")
    else:
        original = Path.read_text

        def guarded(path, *args, **kwargs):
            """Fail if inventory attempts to read the unused recipe."""
            if path.name == "Dockerfile":
                raise AssertionError("unused recipe read")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", guarded)
        assert inspect_image_references(root) == ("agent:1", "judge:1")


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


@pytest.mark.parametrize("value", ["$OTHER", "${OTHER}"])
def test_key_only_arg_uses_an_earlier_literal_arg_default(tmp_path, value):
    """A key-only arg can default to an earlier immutable Dockerfile arg."""
    from ge_api.services.task_runtime import inspect_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text('[task]\nname="example/task"\n')
    (tmp_path / "environment/Dockerfile").write_text(
        f"ARG OTHER=base:1\nARG BASE={value}\nFROM $BASE\n"
    )
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., args: [BASE]}\n"
    )
    assert inspect_image_references(tmp_path) == ("base:1",)


@pytest.mark.parametrize("stored", [False, True], ids=["local", "layered"])
@pytest.mark.parametrize("args", ["[BASE]", "{BASE: null}", "['BASE=old:1', BASE]"])
@pytest.mark.parametrize(
    "dockerfile",
    [
        "ARG BASE\nFROM $BASE\n",
        "ARG BASE=\nFROM $BASE\n",
        "ARG BASE\nARG A=$BASE\nFROM $A\n",
        "ARG BASE=\nARG A=$BASE\nFROM $A\n",
    ],
)
async def test_key_only_compose_arg_without_dockerfile_default_is_refused(
    tmp_path, monkeypatch, stored, args, dockerfile
):
    """A reachable missing build arg cannot be silently omitted from inventory."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import admission_view
    from ge_core.harbor.image_sources import UnresolvedComposeBuildArgument

    monkeypatch.setenv("BASE", "controller-must-not-be-used:1")
    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[task]\nname="example/task"\n')
    (root / "environment/Dockerfile").write_text(dockerfile)
    (root / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build:\n      context: .\n      args: {args}\n"
    )
    if stored:
        storage = LocalFileStorage(tmp_path / "objects")
        digest = (await storage.put_dir_layered(root)).digest
        async with admission_view(storage, digest) as view:
            with pytest.raises(UnresolvedComposeBuildArgument, match="no value"):
                inspect_image_references(view)
    else:
        with pytest.raises(UnresolvedComposeBuildArgument, match="no value"):
            inspect_image_references(root)


def test_key_only_arg_in_unused_or_unreachable_stage_is_safe(tmp_path):
    """An unset arg that does not select a reachable image is allowed."""
    from ge_api.services.task_runtime import inspect_image_references

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text('[task]\nname="example/task"\n')
    (tmp_path / "environment/Dockerfile").write_text(
        "ARG BASE\nFROM $BASE AS unused\nFROM literal:1 AS final\n"
    )
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., args: [BASE]}\n"
    )
    assert inspect_image_references(tmp_path) == ("literal:1",)

    (tmp_path / "environment/Dockerfile").write_text("ARG BASE=\nFROM prefix:1$BASE\n")
    assert inspect_image_references(tmp_path) == ("prefix:1",)

    (tmp_path / "environment/Dockerfile").write_text(
        "ARG BASE=\nARG A=prefix:1$BASE\nFROM $A\n"
    )
    assert inspect_image_references(tmp_path) == ("prefix:1",)


def test_key_only_arg_is_not_confused_with_undeclared_build_options(tmp_path):
    """Distinct Compose arg contracts cannot share a cached recipe analysis."""
    from ge_api.services.task_runtime import inspect_image_references
    from ge_core.harbor.image_sources import UnresolvedComposeBuildArgument

    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text('[task]\nname="example/task"\n')
    (tmp_path / "environment/Dockerfile").write_text("ARG BASE\nFROM $BASE\n")
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  first:\n    build: .\n"
        "  second:\n    build: {context: ., args: [BASE]}\n"
    )
    with pytest.raises(UnresolvedComposeBuildArgument, match="no value"):
        inspect_image_references(tmp_path)


@pytest.mark.parametrize("provider", ["docker", "gcpbatch"])
@pytest.mark.parametrize("group", [False, True])
async def test_key_only_unresolved_arg_refused_before_submit_publication(
    tmp_path, monkeypatch, provider, group
):
    """Both submission lanes refuse an unresolved arg before image publication."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.schemas import SandboxSelection
    from ge_api.services.jobs import JobSubmissionRefused
    from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.config import Settings

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[task]\nname="example/task"\n')
    (root / "environment/Dockerfile").write_text("ARG BASE\nFROM $BASE\n")
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., args: [BASE]}\n"
    )
    storage = LocalFileStorage(tmp_path / "objects")
    digest = (await storage.put_dir_layered(root)).digest
    task = SimpleNamespace(task_id=None, org="example", archive_digest=digest)
    publisher = AsyncMock(return_value=("workflow", "run"))
    binding = AsyncMock()
    mapping = AsyncMock()
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_kw: []
    )
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_bindings", binding)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapping)
    common = dict(
        settings=Settings(),
        storage=storage,
        session=AsyncMock(),
        image_publisher=publisher,
    )
    with pytest.raises(JobSubmissionRefused, match="no value"):
        if group:
            await resolve_run_group_sandboxes(
                SandboxSelection(provider=provider), tasks=[task], **common
            )
        else:
            await resolve_sandbox(
                SandboxSelection(provider=provider), task=task, **common
            )
    binding.assert_not_awaited()
    mapping.assert_not_awaited()
    publisher.assert_not_awaited()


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
