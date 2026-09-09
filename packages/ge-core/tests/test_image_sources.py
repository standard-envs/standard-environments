from pathlib import Path

import pytest

from ge_core.harbor.image_sources import (
    ImageSourceError,
    dockerfile_dependencies,
    inspect_image_sources,
)


def source_task(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n'
        '[environment]\ndocker_image = "task-base:1"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )
    for role, base in (("environment", "alpine:3.22"), ("tests", "task-base:1")):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text(
            f"FROM {base}\nRUN apk add --no-cache bash\n"
            f"RUN echo {role} > /{role}-built\n"
        )
    return root


def test_policy_is_explicit(tmp_path):
    (tmp_path / "task.toml").write_text('[environment]\ndocker_image="shared:1"')
    assert inspect_image_sources(tmp_path) is None


def test_verifier_builds_its_local_base_first(tmp_path):
    sources = inspect_image_sources(source_task(tmp_path))
    assert [r.key for r in sources.ordered("tests")] == [
        "environment/main",
        "tests/main",
    ]
    assert [r.key for r in sources.ordered("environment")] == ["environment/main"]
    assert sources.external_images == ()


def test_cycle_rejected(tmp_path):
    source_task(tmp_path)
    with (tmp_path / "task.toml").open("a") as f:
        f.write('[verifier.environment]\ndocker_image="grader:1"\n')
    (tmp_path / "environment/Dockerfile").write_text("FROM grader:1")
    with pytest.raises(ImageSourceError, match="cycle"):
        inspect_image_sources(tmp_path)


def test_escaping_context_symlink_rejected(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/escape").symlink_to(tmp_path.parent)
    with pytest.raises(ImageSourceError, match="escapes"):
        inspect_image_sources(tmp_path)


def test_multistage_and_arg_dependencies():
    assert dockerfile_dependencies(
        "ARG BASE=alpine:3.22\nFROM $BASE AS a\nFROM scratch\nCOPY --from=a /a /a\n", {}
    ) == ("alpine:3.22",)
    with pytest.raises(ImageSourceError, match="unresolved"):
        dockerfile_dependencies("FROM ${UNKNOWN}", {})


def test_compose_contexts_and_shared_images(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/side").mkdir()
    (tmp_path / "environment/side/Dockerfile").write_text("FROM task-base:1")
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    build: ./side\n    image: task-side:1\n"
        "  db:\n    image: shared-db:1\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.external_images == ("shared-db:1",)
    assert [r.key for r in sources.ordered("environment")] == [
        "environment/main",
        "environment/side",
    ]


@pytest.mark.parametrize("build", ["{context: /tmp}", "{context: ., secrets: [token]}"])
def test_unsupported_build_never_silently_changes_behavior(tmp_path, build):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build: {build}\n"
    )
    with pytest.raises(ImageSourceError):
        inspect_image_sources(tmp_path)
