"""The local lane pins every frozen image alias to its digest, so a build or a
service never reads a tag another job may have moved in the shared daemon."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from harbor.environments.base import ExecResult
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from ge_core.harbor.pinned_environment import (
    PinnedDockerEnvironment,
    effective_services,
    pin_overlay,
)

BUN = "docker.io/oven/bun@sha256:" + "fd" * 32
ENV = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/x-env@sha256:" + "4c" * 32
PINS = {"oven/bun:1.2.15-debian": BUN, "x-env:1": ENV}
CONTEXTS = {
    "oven/bun:1.2.15-debian": f"docker-image://{BUN}",
    "x-env:1": f"docker-image://{ENV}",
}
BUILD = {"context": "/task/environment", "dockerfile": "Dockerfile"}


def test_every_building_service_gets_each_alias_as_a_named_context() -> None:
    """`FROM alias` resolves to the frozen digest in any service Compose builds."""
    services = {"main": {"build": BUILD}, "world": {"build": BUILD}}
    assert pin_overlay(PINS, services) == {
        "services": {
            "main": {"build": {"additional_contexts": CONTEXTS}},
            "world": {"build": {"additional_contexts": CONTEXTS}},
        }
    }


def test_an_empty_build_mapping_is_still_a_build() -> None:
    """Review (Codex, PR 666): `build: {}` builds from `.`, so it is pinned too."""
    overlay = pin_overlay(PINS, {"world": {"build": {}}})
    assert overlay["services"]["world"]["build"] == {"additional_contexts": CONTEXTS}


def test_a_service_that_only_names_an_alias_starts_from_its_digest() -> None:
    """An image that is not a frozen alias is left as the task wrote it."""
    services = {"db": {"image": "x-env:1"}, "cache": {"image": "redis:7"}}
    assert pin_overlay(PINS, services) == {"services": {"db": {"image": ENV}}}


def test_overlay_maps_a_digest_alias_to_another_digest_of_its_image() -> None:
    """A pinned multi-arch index runs from the manifest its registry row names."""
    alias = f"org/image@sha256:{'a' * 64}"
    assert pin_overlay({alias: ENV}, {"main": {"image": alias}}) == {
        "services": {"main": {"image": ENV}}
    }


def test_overlay_refuses_a_digest_alias_whose_target_has_no_digest() -> None:
    """A direct overlay cannot replace a task's digest with a mutable tag."""
    from ge_core.harbor.local_image_staging import LocalImageUnavailable

    alias = f"org/image@sha256:{'a' * 64}"
    with pytest.raises(LocalImageUnavailable, match="digest"):
        pin_overlay({alias: "registry.example/image:1"}, {"main": {"image": alias}})


def test_a_building_service_keeps_its_output_tag() -> None:
    """Review (Codex, PR 666): with `build`, `image` is the tag Compose writes, and
    Compose refuses a digest there; only the build's contexts are pinned."""
    services = {"out": {"image": "x-env:1", "build": BUILD}}
    assert pin_overlay(PINS, services) == {
        "services": {"out": {"build": {"additional_contexts": CONTEXTS}}}
    }


def test_a_consumer_of_a_built_tag_runs_the_build_output() -> None:
    """Review (Codex, PR 666): one service builds and tags `x-env:1`, another runs
    that tag; the consumer keeps the fresh build, as it did before pinning."""
    services = {
        "builder": {"image": "x-env:1", "build": BUILD},
        "consumer": {"image": "x-env:1"},
        "other": {"image": "oven/bun:1.2.15-debian"},
    }
    assert pin_overlay(PINS, services) == {
        "services": {
            "builder": {"build": {"additional_contexts": CONTEXTS}},
            "other": {"image": BUN},
        }
    }


def test_a_context_the_task_names_itself_is_kept() -> None:
    """Review (Codex, PR 666): `additional_contexts: {x-env:1: service:builder}` is
    the task's own answer for that name; only the names it leaves open are pinned."""
    own = BUILD | {"additional_contexts": {"x-env:1": "service:builder"}}
    services = {
        "child": {"build": own},
        "full": {"build": BUILD | {"additional_contexts": PINS}},
    }
    assert pin_overlay(PINS, services) == {
        "services": {
            "child": {
                "build": {
                    "additional_contexts": {
                        "oven/bun:1.2.15-debian": f"docker-image://{BUN}"
                    }
                }
            }
        }
    }


def test_an_image_mount_of_an_alias_is_pinned() -> None:
    """Review (Codex, PR 666): `type: image` mounts read the tag at `up`. Compose
    merges volumes by target, so the overlay repeats the entry with the digest."""
    mount = {"type": "image", "source": "x-env:1", "target": "/img", "read_only": True}
    data = {"type": "volume", "source": "x-env:1", "target": "/data"}
    other = {"type": "image", "source": "redis:7", "target": "/redis"}
    services = {"main": {"image": ENV, "volumes": [mount, data, other]}}
    assert pin_overlay(PINS, services) == {
        "services": {"main": {"volumes": [mount | {"source": ENV}]}}
    }


def test_a_tasks_own_image_context_of_an_alias_is_pinned() -> None:
    """`docker-image://<alias>` is a tag read like any other; it becomes the digest."""
    own = BUILD | {"additional_contexts": PINS | {"x-env:1": "docker-image://x-env:1"}}
    assert pin_overlay(PINS, {"child": {"build": own}}) == {
        "services": {
            "child": {
                "build": {"additional_contexts": {"x-env:1": f"docker-image://{ENV}"}}
            }
        }
    }


def test_a_malformed_service_image_is_left_for_compose_to_report() -> None:
    """Review (Sonnet): a list-valued `image` is unhashable; it pins nothing here."""
    services = {"db": {"image": ["x-env:1"]}, "ok": {"image": "x-env:1"}}
    assert pin_overlay(PINS, services) == {"services": {"ok": {"image": ENV}}}


def test_a_model_that_uses_no_alias_adds_nothing() -> None:
    """No build and no alias image: the overlay is empty and no file is written."""
    assert pin_overlay(PINS, {"main": {"image": ENV}}) == {}
    assert pin_overlay({}, {"main": {"build": BUILD}}) == {}


def test_the_model_is_read_past_composes_warnings() -> None:
    """Harbor returns stderr with stdout, so warnings precede the JSON model."""
    output = (
        'time="2026-10-03T11:28:38-04:00" level=warning msg="{obsolete}"\n'
        + json.dumps({"name": "p", "services": {"main": {"image": "a"}}}, indent=2)
        + "\n"
    )
    assert effective_services(output) == {"main": {"image": "a"}}


def test_output_without_a_model_is_an_error() -> None:
    """No model means no pins can be chosen, so the start must not go on."""
    with pytest.raises(RuntimeError, match="cannot be pinned"):
        effective_services('level=warning msg="nothing here"\n')


class _Compose:
    """Stands in for Harbor's compose runner: records each command with the
    compose files it would pass, and answers `config` with *services*."""

    def __init__(self, services: dict[str, Any] | None) -> None:
        self.services = services
        self.calls: list[tuple[str, list[Path]]] = []

    async def __call__(
        self, env: DockerEnvironment, command: list[str], **_: Any
    ) -> ExecResult:
        self.calls.append((command[0], list(env._docker_compose_paths)))
        if command[0] != "config":
            return ExecResult(stdout="", stderr=None, return_code=0)
        if self.services is None:
            raise RuntimeError("Docker compose command failed")
        model = json.dumps({"services": self.services}, indent=2)
        return ExecResult(stdout=model, stderr=None, return_code=0)


async def _harbor_start(self: DockerEnvironment, force_build: bool) -> None:
    """Harbor's order: build, a `down` whose failure it ignores, then `up`."""
    await self._run_docker_compose_command(["build"])
    with contextlib.suppress(RuntimeError):
        await self._run_docker_compose_command(["down", "--remove-orphans"])
    await self._run_docker_compose_command(["up", "--detach", "--wait"])


def _environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    compose: _Compose,
    *,
    config: EnvironmentConfig | None = None,
    frozen: dict[str, str] | None = None,
) -> PinnedDockerEnvironment:
    """A pinned environment whose Harbor start and compose runner are stand-ins."""
    monkeypatch.setattr(DockerEnvironment, "start", _harbor_start)

    async def run(self: DockerEnvironment, command: list[str], **kw: Any) -> ExecResult:
        return await compose(self, command, **kw)

    monkeypatch.setattr(DockerEnvironment, "_run_docker_compose_command", run)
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
        task_env_config=config or EnvironmentConfig(),
        frozen_images=frozen,
    )


def test_environment_refuses_a_digest_alias_whose_target_has_no_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct environment construction cannot bypass digest validation."""
    from ge_core.harbor.local_image_staging import LocalImageUnavailable

    alias = f"org/image@sha256:{'a' * 64}"
    with pytest.raises(LocalImageUnavailable, match="digest"):
        _environment(
            tmp_path,
            monkeypatch,
            _Compose({}),
            frozen={alias: "registry.example/image:1"},
        )


async def test_start_pins_from_composes_own_model(tmp_path, monkeypatch) -> None:
    """Compose resolves the files once without the overlay; every command after
    carries the overlay last, so no task file can undo a pin."""
    compose = _Compose({"main": {"build": BUILD}, "db": {"image": "x-env:1"}})
    env = _environment(tmp_path, monkeypatch, compose, frozen=PINS)

    await env.start(False)

    assert [name for name, _ in compose.calls] == ["config", "build", "down", "up"]
    overlay = env.trial_paths.trial_dir / "pinned-images-environment.json"
    assert overlay not in compose.calls[0][1]
    assert all(paths[-1] == overlay for _, paths in compose.calls[1:])
    assert json.loads(overlay.read_text()) == {
        "services": {
            "main": {"build": {"additional_contexts": CONTEXTS}},
            "db": {"image": ENV},
        }
    }


async def test_a_prebuilt_alias_runs_from_its_digest(tmp_path, monkeypatch) -> None:
    """`docker_image = alias` starts the frozen digest, whatever the tag names now."""
    compose = _Compose({"main": {"image": ENV}})
    config = EnvironmentConfig(docker_image="x-env:1")
    env = _environment(tmp_path, monkeypatch, compose, config=config, frozen=PINS)

    await env.start(False)

    assert env.task_env_config.docker_image == ENV
    assert env._env_vars.prebuilt_image_name == ENV


async def test_an_unresolved_model_stops_the_start(tmp_path, monkeypatch) -> None:
    """Harbor ignores a failed `down`; the pin is retried on `up`, so a start whose
    model cannot be read never brings a container up unpinned."""

    async def prebuilt_start(self: DockerEnvironment, force_build: bool) -> None:
        with contextlib.suppress(RuntimeError):
            await self._run_docker_compose_command(["down", "--remove-orphans"])
        await self._run_docker_compose_command(["up", "--detach", "--wait"])

    compose = _Compose(None)
    env = _environment(tmp_path, monkeypatch, compose, frozen=PINS)
    monkeypatch.setattr(DockerEnvironment, "start", prebuilt_start)

    with pytest.raises(RuntimeError):
        await env.start(False)

    assert {name for name, _ in compose.calls} == {"config"}


@pytest.mark.parametrize("frozen", [None, {BUN: BUN}])
async def test_with_no_alias_harbor_starts_unchanged(
    tmp_path, monkeypatch, frozen
) -> None:
    """Nothing frozen, or only a digest named as itself: no model is read and no
    overlay is passed."""
    compose = _Compose({"main": {"build": BUILD}})
    env = _environment(tmp_path, monkeypatch, compose, frozen=frozen)
    before = env._docker_compose_paths

    await env.start(False)

    assert [name for name, _ in compose.calls] == ["build", "down", "up"]
    assert env._docker_compose_paths == before


def _docker(*argv: str, cwd: Path | None = None) -> str:
    """Run docker and return its stdout; a failure fails the test with stderr."""
    done = subprocess.run(
        ["docker", *argv], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _resolved(directory: Path, *files: str) -> dict[str, Any]:
    """Compose's effective services for *files*, read the way Harbor returns it."""
    flags = [flag for name in files for flag in ("-f", name)]
    done = subprocess.run(
        ["docker", "compose", *flags, "config", "--format", "json"],
        cwd=directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=True,
    )
    return effective_services(done.stdout)


@pytest.mark.docker
def test_pins_follow_what_compose_resolves(tmp_path, monkeypatch) -> None:
    """Review (Codex, PR 666): `!reset`, a later file's image, `build: {}`, an image
    mount and an interpolated image are Compose's to resolve; the pins follow it."""
    (tmp_path / "Dockerfile").write_text("FROM x-env:1\n")
    (tmp_path / "a.yaml").write_text(
        'version: "3"\n'
        "services:\n"
        "  empty:\n    build: {}\n"
        "  replaced:\n    image: x-env:1\n"
        "  unbuilt:\n    image: x-env:1\n    build: .\n"
        "  interpolated:\n    image: ${GE_PIN_TEST_IMAGE}\n"
        "  mounted:\n    image: redis:7\n    volumes:\n"
        "      - {type: image, source: x-env:1, target: /img}\n"
    )
    (tmp_path / "b.yaml").write_text(
        "services:\n"
        "  replaced:\n    image: redis:7\n"
        "  unbuilt:\n    build: !reset null\n"
    )
    monkeypatch.setenv("GE_PIN_TEST_IMAGE", "x-env:1")

    overlay = pin_overlay(PINS, _resolved(tmp_path, "a.yaml", "b.yaml"))

    (mount,) = overlay["services"].pop("mounted")["volumes"]
    assert (mount["type"], mount["source"], mount["target"]) == ("image", ENV, "/img")
    assert overlay == {
        "services": {
            "empty": {"build": {"additional_contexts": CONTEXTS}},
            "unbuilt": {"image": ENV},
            "interpolated": {"image": ENV},
        }
    }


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
    service = {"image": "ge-pin-race:1", "build": {"context": "."}}
    (tmp_path / "base.json").write_text(json.dumps({"services": {"main": service}}))
    overlay = pin_overlay({alias: frozen}, _resolved(tmp_path, "base.json"))
    (tmp_path / "overlay.json").write_text(json.dumps(overlay))
    probe = ["run", "--rm", "ge-pin-race:1", "sh", "-c", "test -f /etc/alpine-release"]
    try:
        _docker("tag", "busybox:1.36", alias)  # the other job's retag
        _docker("compose", "-f", "base.json", "build", "--no-cache", cwd=tmp_path)
        moved = subprocess.run(["docker", *probe], capture_output=True, check=False)
        assert moved.returncode != 0, "the plain build should have taken the moved tag"

        files = ["-f", "base.json", "-f", "overlay.json"]
        _docker("compose", *files, "build", "--no-cache", cwd=tmp_path)
        _docker(*probe)
    finally:
        subprocess.run(
            ["docker", "rmi", "-f", alias, "ge-pin-race:1"],
            capture_output=True,
            check=False,
        )


async def test_the_pin_overlay_reads_the_host_platform_off_the_loop(
    tmp_path, monkeypatch
) -> None:
    """`docker info` is a subprocess; the overlay write must not run it on the loop."""
    import threading

    from ge_core.harbor import pinned_environment

    loop_thread = threading.get_ident()
    probed_on: list[int] = []

    def host() -> str:
        """Record the thread the probe runs on and report the host's platform."""
        probed_on.append(threading.get_ident())
        return "linux/amd64"

    monkeypatch.setattr(pinned_environment, "host_platform", host)
    compose = _Compose({"main": {"build": BUILD}, "db": {"image": "x-env:1"}})
    env = _environment(tmp_path, monkeypatch, compose, frozen=PINS)

    await env.start(False)

    assert probed_on and probed_on[0] != loop_thread
