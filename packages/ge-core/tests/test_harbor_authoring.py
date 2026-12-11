import tomllib
from importlib.metadata import version

import pytest
from harbor.models.task.config import TaskConfig

from ge_cli_core.human_review import resolve_human_review
from ge_core.harbor.authoring import (
    AuthoringCompileError,
    ConfigOperation,
    compile_task_toml,
)
from ge_core.harbor.authoring_paths import AuthoringPathError, editable_authoring_path
from ge_core.harbor.authoring_schema import task_authoring_schema

SOURCE = """schema_version = "1.4"
# preserved comment
[task]
name = "acme/demo"
[environment]
cpus = 1
"""


def test_schema_is_derived_from_pinned_harbor() -> None:
    schema = task_authoring_schema()
    assert schema["harbor_version"] == version("harbor")
    assert schema["schema_version"] == str(
        TaskConfig.model_fields["schema_version"].default
    )
    assert schema["schema_digest"].startswith("sha256:")
    assert "environment" in schema["root"]["properties"]


def test_compile_applies_typed_operations_and_validates() -> None:
    result = compile_task_toml(
        SOURCE,
        [ConfigOperation("set", ("environment", "cpus"), 4)],
    )
    assert tomllib.loads(result.task_toml)["environment"]["cpus"] == 4
    assert "# preserved comment" in result.task_toml
    assert result.changed


def test_compile_supports_all_repeatable_operations() -> None:
    source = SOURCE.replace(
        "[task]",
        'artifacts = ["first", "second"]\n[task]',
    )

    inserted = compile_task_toml(
        source,
        [ConfigOperation("insert", ("artifacts",), "middle", index=1)],
    )
    moved = compile_task_toml(
        inserted.task_toml,
        [ConfigOperation("move", ("artifacts",), index=0, from_index=2)],
    )
    deleted = compile_task_toml(
        moved.task_toml,
        [ConfigOperation("delete", ("artifacts",), index=1)],
    )

    assert inserted.config["artifacts"] == ["first", "middle", "second"]
    assert moved.config["artifacts"] == ["second", "first", "middle"]
    assert deleted.config["artifacts"] == ["second", "middle"]


def test_compile_remove_preserves_surrounding_toml_and_noop_is_unchanged() -> None:
    removed = compile_task_toml(
        SOURCE,
        [ConfigOperation("remove", ("environment", "cpus"))],
    )
    noop = compile_task_toml(SOURCE, [])

    assert "cpus" not in removed.config["environment"]
    assert "# preserved comment" in removed.task_toml
    assert noop.task_toml == SOURCE
    assert noop.config == tomllib.loads(SOURCE)
    assert noop.changed is False


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        (ConfigOperation("set", ("missing", "value"), 1), "path does not exist"),
        (ConfigOperation("delete", ("artifacts",), index=10), "invalid delete"),
        (
            ConfigOperation("move", ("artifacts",), index=0, from_index=10),
            "invalid move",
        ),
        (ConfigOperation("set", ("environment", "cpus"), "four"), "Harbor schema"),
    ],
)
def test_compile_reports_invalid_operations_without_mutating_source(
    operation: ConfigOperation, message: str
) -> None:
    source = SOURCE.replace(
        "[task]",
        'artifacts = ["first"]\n[task]',
    )

    with pytest.raises(AuthoringCompileError, match=message):
        compile_task_toml(source, [operation])

    assert tomllib.loads(source)["environment"]["cpus"] == 1


def test_compile_rejects_invalid_source_toml() -> None:
    with pytest.raises(AuthoringCompileError, match="does not parse"):
        compile_task_toml("[task\n", [])


def test_compile_rejects_invalid_recognized_human_review_metadata() -> None:
    """Authoring cannot save a task with a malformed recognized review opt-out."""
    source = SOURCE + "\n[metadata.ge]\nhuman_review_enabled = 1\n"
    with pytest.raises(AuthoringCompileError, match="human_review_enabled"):
        compile_task_toml(source, [])


@pytest.mark.parametrize(
    "operations",
    [[], [ConfigOperation("set", ("environment", "cpus"), 4)]],
    ids=["instruction-only", "config-edit"],
)
def test_compile_preserves_enablement_requiring_repository_defaults(
    operations: list[ConfigOperation],
) -> None:
    """Draft edits preserve repository-dependent metadata for contextual resolution."""
    source = SOURCE + "\n[metadata.ge]\nhuman_review_enabled = true\n"
    result = compile_task_toml(source, operations)

    assert result.config["metadata"] == {"ge": {"human_review_enabled": True}}
    assert "metadata.human_review" not in result.task_toml
    with pytest.raises(ValueError, match="requires a human review descriptor"):
        resolve_human_review(result.config)


@pytest.mark.parametrize(
    "declaration",
    [
        '[metadata.ge]\nhuman_review_enabled = "true"\n',
        '[metadata.ge]\nmachine_result_role = "unknown"\n',
        "[metadata.human_review]\nversion = 88\n",
    ],
    ids=["nonboolean-enablement", "invalid-role", "invalid-inline-descriptor"],
)
def test_compile_deferred_defaults_still_reject_invalid_declarations(
    declaration: str,
) -> None:
    """Deferring repository context does not defer self-contained validation."""
    with pytest.raises(AuthoringCompileError, match="human review contract"):
        compile_task_toml(SOURCE + "\n" + declaration, [])


def test_authoring_path_policy() -> None:
    for path in (
        "instruction.md",
        "README.md",
        ".gitignore",
        "environment/Dockerfile",
        "solution/solve.sh",
        "tests/test.sh",
        "steps/one/workdir/setup.sh",
    ):
        assert editable_authoring_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../secret",
        "environment/../secret",
        "environment//Dockerfile",
        "environment\\Dockerfile",
        "task.toml",
        ".git/config",
        "steps/only-name",
        "other/file.txt",
        "\ud800",
        f"environment/{'x' * 256}",
    ],
    ids=[
        "empty",
        "absolute",
        "parent-traversal",
        "embedded-parent-traversal",
        "empty-segment",
        "backslash",
        "task-metadata",
        "git-metadata",
        "incomplete-step-path",
        "unsupported-root",
        "lone-surrogate",
        "segment-exceeds-255-bytes",
    ],
)
def test_authoring_path_policy_rejects_unsafe_or_unsupported_paths(path: str) -> None:
    with pytest.raises(AuthoringPathError):
        editable_authoring_path(path)
