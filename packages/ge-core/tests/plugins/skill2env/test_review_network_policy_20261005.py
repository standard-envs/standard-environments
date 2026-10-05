"""Reviewed source policy stays distinct from registry transport and RUN flags."""

from pathlib import Path

import pytest

from ge_core.harbor.image_build import TaskImageBuilder, TaskImageBuildError
from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
from ge_core.harbor.source_approval import approved_source_images
from ge_core.harbor.source_network import registry_fetch_policy


def _task(root: Path, instruction: str, mode: str = "none") -> Path:
    """Write a real on-demand task whose sole base has an immutable approval."""
    root.mkdir()
    hosts = '["example.com"]' if mode == "allowlist" else "[]"
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n'
        f'[metadata.ge.build_network]\nmode="{mode}"\nallowed_hosts={hosts}\n'
        '[metadata.ge.source_images]\n"alpine:3.22"="docker.io/library/alpine'
        "@sha256:" + "a" * 64 + '"\n[environment]\ndocker_image="task-base:1"\n'
    )
    (root / "environment").mkdir()
    (root / "environment/Dockerfile").write_text(
        "FROM alpine:3.22\n" + instruction + "\n"
    )
    return root


@pytest.mark.parametrize("port", ["80", "443"])
def test_registry_transport_extracts_hostname_without_rewriting_approval(port):
    """Registry authorities retain their exact approval while proxy hosts omit ports."""
    reference = f"registry.example.com:{port}/team/base@sha256:" + "a" * 64
    images = {"base:1": reference}
    assert registry_fetch_policy(images).allowed_hosts == ("registry.example.com",)
    assert images == {"base:1": reference}


@pytest.mark.parametrize("port", ["80", "443"])
def test_explicit_docker_hub_port_is_refused_before_builder_allocation(tmp_path, port):
    """An explicit port is not Docker Hub's canonical registry transport alias."""
    root = _task(tmp_path / "task", "RUN true")
    config = root / "task.toml"
    config.write_text(
        config.read_text().replace("docker.io/library", f"docker.io:{port}/library")
    )
    state = tmp_path / "state"
    with pytest.raises(TaskImageBuildError, match="Docker Hub.*port"):
        TaskImageBuilder(
            inspect_image_sources(root), "environment", tmp_path / "events", state
        )
    assert not state.exists()


@pytest.mark.parametrize("port", ["5000", "0", "65536"])
def test_unsupported_registry_transport_is_refused_before_builder_allocation(
    tmp_path, port
):
    """The DNS allowlist cannot silently widen its established HTTP/HTTPS transport."""
    root = _task(tmp_path / "task", "RUN true")
    config = root / "task.toml"
    config.write_text(
        config.read_text().replace(
            "docker.io/library", f"registry.example.com:{port}/library"
        )
    )
    state = tmp_path / "state"
    with pytest.raises(TaskImageBuildError, match="registry.*port"):
        TaskImageBuilder(
            inspect_image_sources(root), "environment", tmp_path / "events", state
        )
    assert not state.exists()


@pytest.mark.parametrize(
    "instruction",
    [
        "RUN --network=default true",
        "RUN --network=host true",
        'RUN --network="default" true',
        "RUN '--network=default' true",
        "RUN " + "\\" + "\n --network=default true",
        "RUN --mount=type=tmpfs,target=/tmp --network=default true",
        "RUN --network=none --network=default true",
    ],
)
def test_offline_run_override_is_refused_before_builder_allocation(
    tmp_path, instruction
):
    """Admission enforces the offline policy before creating builder resources."""
    root = _task(tmp_path / "task", instruction)
    state = tmp_path / "state"
    with pytest.raises(TaskImageBuildError, match="offline.*RUN.*network"):
        TaskImageBuilder(
            inspect_image_sources(root), "environment", tmp_path / "events", state
        )
    assert not state.exists()


@pytest.mark.parametrize(
    "instruction",
    [
        "RUN --network=none true",
        'RUN --network="none" true',
        "RUN echo --network=default",
        'RUN printf "%s" "--network=host"',
        "RUN <<'SCRIPT'\nRUN --network=default true\nSCRIPT",
        'RUN ["echo", "--network=default"]',
    ],
)
def test_offline_policy_does_not_match_shell_arguments_or_heredoc_bodies(
    tmp_path, instruction
):
    """Only leading instruction flags declare RUN networking behavior."""
    root = _task(tmp_path / "task", instruction)
    sources = inspect_image_sources(root)
    assert approved_source_images(root, sources) == {
        "alpine:3.22": "docker.io/library/alpine@sha256:" + "a" * 64
    }


def test_allowlisted_build_keeps_default_run_networking(tmp_path):
    """An allowlisted task keeps its existing proxy-controlled RUN semantics."""
    root = _task(tmp_path / "task", "RUN --network=default true", "allowlist")
    assert approved_source_images(root, inspect_image_sources(root))


def test_offline_policy_checks_every_packaged_recipe(tmp_path):
    """Verifier recipes receive the same offline admission as agent recipes."""
    root = _task(tmp_path / "task", "RUN --network=none true")
    (root / "tests").mkdir()
    (root / "tests/Dockerfile").write_text(
        "FROM alpine:3.22\nRUN --network=default true\n"
    )
    with pytest.raises(ImageSourceError, match="offline.*RUN.*network"):
        approved_source_images(root, inspect_image_sources(root))
