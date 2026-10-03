"""The local lane pins every frozen image alias to its digest, so a build or a
service never reads a tag another job may have moved in the shared daemon."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from ge_core.harbor.pinned_environment import PinnedDockerEnvironment, pin_overlay

BUN = "docker.io/oven/bun@sha256:" + "fd" * 32
ENV = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/x-env@sha256:" + "4c" * 32
PINS = {"oven/bun:1.2.15-debian": BUN, "x-env:1": ENV, BUN: BUN}


def test_a_built_main_service_gets_every_alias_as_a_named_context() -> None:
    """`FROM alias` resolves to the frozen digest; a digest as itself is no alias."""
    assert pin_overlay(PINS, [], main_builds=True) == {
        "services": {
            "main": {
                "build": {
                    "additional_contexts": {
                        "oven/bun:1.2.15-debian": f"docker-image://{BUN}",
                        "x-env:1": f"docker-image://{ENV}",
                    }
                }
            }
        }
    }


def test_a_prebuilt_main_service_gets_no_build_section() -> None:
    """Compose would treat an added `build` as a build request for a pulled image."""
    assert pin_overlay(PINS, [], main_builds=False) == {}


def test_task_compose_services_are_pinned_by_what_they_declare() -> None:
    """A building service gets the contexts; one naming an alias gets its digest."""
    compose = {
        "services": {
            "world": {"build": {"context": "./world"}},
            "db": {"image": "x-env:1"},
            "cache": {"image": "redis:7"},
        }
    }
    overlay = pin_overlay(PINS, [compose], main_builds=False)
    contexts = overlay["services"]["world"]["build"]["additional_contexts"]
    assert contexts["oven/bun:1.2.15-debian"] == f"docker-image://{BUN}"
    assert overlay["services"]["db"] == {"image": ENV}
    assert "cache" not in overlay["services"]


def test_a_malformed_service_image_is_left_for_compose_to_report() -> None:
    """Review (Sonnet): a list-valued `image` is unhashable; it pins nothing here."""
    compose = {"services": {"db": {"image": ["x-env:1"]}, "ok": {"image": "x-env:1"}}}
    overlay = pin_overlay(PINS, [compose], main_builds=False)
    assert overlay == {"services": {"ok": {"image": ENV}}}


def test_a_job_with_no_aliases_adds_nothing() -> None:
    """Only a digest named as itself was frozen, so there is nothing to pin."""
    assert pin_overlay({BUN: BUN}, [], main_builds=True) == {}


def _environment(tmp_path: Path, config: EnvironmentConfig) -> PinnedDockerEnvironment:
    """A pinned environment over an `environment/` directory with a Dockerfile."""
    directory = tmp_path / "task" / "environment"
    directory.mkdir(parents=True)
    (directory / "Dockerfile").write_text("FROM oven/bun:1.2.15-debian\n")
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir(parents=True)
    return PinnedDockerEnvironment(
        environment_dir=directory,
        environment_name="pinned",
        session_id="pinned",
        trial_paths=trial,
        task_env_config=config,
        frozen_images=PINS,
    )


async def test_start_hands_harbor_the_overlay_last(tmp_path, monkeypatch) -> None:
    """The overlay is the last compose file, so the task's files cannot undo a pin."""
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = _environment(tmp_path, EnvironmentConfig())

    await env.start(False)

    start.assert_awaited_once_with(False)
    overlay = env._docker_compose_paths[-1]
    written = json.loads(overlay.read_text())
    contexts = written["services"]["main"]["build"]["additional_contexts"]
    assert contexts["oven/bun:1.2.15-debian"] == f"docker-image://{BUN}"


async def test_a_prebuilt_alias_runs_from_its_digest(tmp_path, monkeypatch) -> None:
    """`docker_image = alias` starts the frozen digest, whatever the tag names now."""
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = _environment(tmp_path, EnvironmentConfig(docker_image="x-env:1"))

    await env.start(False)

    assert env.task_env_config.docker_image == ENV
    assert env._env_vars.prebuilt_image_name == ENV


async def test_without_frozen_images_harbor_starts_unchanged(
    tmp_path, monkeypatch
) -> None:
    """No overlay file is written or passed when the job froze nothing."""
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    directory = tmp_path / "task" / "environment"
    directory.mkdir(parents=True)
    (directory / "Dockerfile").write_text("FROM scratch\n")
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir(parents=True)
    env = PinnedDockerEnvironment(
        environment_dir=directory,
        environment_name="plain",
        session_id="plain",
        trial_paths=trial,
        task_env_config=EnvironmentConfig(),
    )
    before = env._docker_compose_paths

    await env.start(False)

    assert env._docker_compose_paths == before


def _docker(*argv: str, cwd: Path | None = None) -> str:
    """Run docker and return its stdout; a failure fails the test with stderr."""
    done = subprocess.run(
        ["docker", *argv], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.docker
def test_a_real_build_uses_the_pinned_digest_after_the_alias_moves(tmp_path) -> None:
    """The race, end to end: another job retags the alias before the build; a plain
    build takes the moved tag, the overlay build takes the frozen digest."""
    alias = "ge-pin-race-base:1"
    _docker("pull", "--quiet", "alpine:3")
    _docker("pull", "--quiet", "busybox:1.36")
    digests = json.loads(
        _docker("image", "inspect", "alpine:3", "-f", "{{json .RepoDigests}}")
    )
    frozen = "docker.io/library/" + next(d for d in digests if d.startswith("alpine@"))
    (tmp_path / "Dockerfile").write_text(f"FROM {alias}\nRUN true\n")
    (tmp_path / "base.json").write_text(
        json.dumps(
            {
                "services": {
                    "main": {"image": "ge-pin-race:1", "build": {"context": "."}}
                }
            }
        )
    )
    overlay = pin_overlay({alias: frozen}, [], main_builds=True)
    (tmp_path / "overlay.json").write_text(json.dumps(overlay))
    probe = ["run", "--rm", "ge-pin-race:1", "sh", "-c", "test -f /etc/alpine-release"]
    try:
        _docker("tag", "busybox:1.36", alias)  # the other job's retag
        _docker("compose", "-f", "base.json", "build", "--no-cache", cwd=tmp_path)
        moved = subprocess.run(["docker", *probe], capture_output=True, check=False)
        assert moved.returncode != 0, "the plain build should have taken the moved tag"

        _docker(
            "compose",
            "-f",
            "base.json",
            "-f",
            "overlay.json",
            "build",
            "--no-cache",
            cwd=tmp_path,
        )
        _docker(*probe)
    finally:
        subprocess.run(
            ["docker", "rmi", "-f", alias, "ge-pin-race:1"],
            capture_output=True,
            check=False,
        )
