"""233c-2: build the batch-runner image on demand, one executor per environment.

Selection is data -- `Settings.runner_image_build_executor` keys
`RUNNER_IMAGE_BUILD_EXECUTORS` -- never an if-chain (rule 13).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ge_core.config import Settings
from ge_core.runner_contract import repo_root

_BUILD_SCRIPT = "scripts/build_batch_runner_image.py"
_BUILD_TIMEOUT_SECONDS = 1800.0
_PUSHED_PREFIX = "pushed "


@dataclass(frozen=True, slots=True)
class RunnerImageBuildOutcome:
    """What an executor actually did, recorded on the row either way."""

    argv: list[str]
    #: Env var *names* the executor set, never values (may hold secrets).
    env_keys: list[str]
    pushed_digest: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RunnerImageBuildExecutor:
    name: str
    build: Callable[[str, Settings], Awaitable[RunnerImageBuildOutcome]]


def _registry_from_runner_image(runner_image: str | None) -> str | None:
    """Strip `/batch-runner[:@]...`, the way the Makefile's `sed` derives
    `GE_BATCH_REGISTRY` from `.env` -- reads the same setting, never `.env` again."""
    if not runner_image:
        return None
    prefix = runner_image.rsplit("/batch-runner", 1)[0]
    return prefix or None


def _parse_pushed_digest(stdout: str) -> str | None:
    """`scripts/build_batch_runner_image.py` prints `pushed <ref>` as its last
    line on a successful push (its own `main()`) -- the sole contract parsed here."""
    for line in reversed(stdout.strip().splitlines()):
        if line.startswith(_PUSHED_PREFIX):
            return line[len(_PUSHED_PREFIX) :].strip()
    return None


async def _run_subprocess(
    argv: list[str], env: dict[str, str], cwd: str
) -> tuple[int, str, str]:
    """Isolated so tests fake the build without touching a real subprocess."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(
        process.communicate(), timeout=_BUILD_TIMEOUT_SECONDS
    )
    return (
        process.returncode or 0,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )


async def _beast_ssh_build(digest: str, settings: Settings) -> RunnerImageBuildOutcome:
    """The documented dev flow (`docs/implementation/aws-batch.md`,
    `okf/runbooks/isolated-worktree-dev-stack.md`): the build script staged
    locally, `docker buildx` pointed at beast's daemon over SSH."""
    del digest  # the script bakes the current checkout's own contract digest
    root = repo_root()
    if root is None:
        return RunnerImageBuildOutcome(
            argv=[], env_keys=[], error="no checkout available to build from"
        )
    registry = _registry_from_runner_image(settings.gcpbatch.runner_image)
    if not registry:
        return RunnerImageBuildOutcome(
            argv=[],
            env_keys=[],
            error="GE_GCPBATCH__RUNNER_IMAGE is unset; cannot derive a registry",
        )
    argv = ["uv", "run", "python", _BUILD_SCRIPT, "--registry", registry]
    build_env = {**os.environ, "DOCKER_HOST": "ssh://beast"}
    try:
        code, out, err = await _run_subprocess(argv, build_env, str(root))
    except (OSError, TimeoutError) as exc:
        return RunnerImageBuildOutcome(
            argv=argv,
            env_keys=["DOCKER_HOST"],
            error=f"{type(exc).__name__}: {exc}",
        )
    if code != 0:
        tail = err.strip().splitlines()
        return RunnerImageBuildOutcome(
            argv=argv,
            env_keys=["DOCKER_HOST"],
            error=f"exit {code}: {tail[-1][:400] if tail else 'no stderr'}",
        )
    pushed = _parse_pushed_digest(out)
    if pushed is None:
        return RunnerImageBuildOutcome(
            argv=argv,
            env_keys=["DOCKER_HOST"],
            error="build exited 0 but printed no `pushed <ref>` line",
        )
    return RunnerImageBuildOutcome(
        argv=argv, env_keys=["DOCKER_HOST"], pushed_digest=pushed
    )


async def _cloud_build_not_implemented(
    digest: str, settings: Settings
) -> RunnerImageBuildOutcome:
    """TODO (233c-2): a Cloud Build step + Artifact Registry push for a
    GCP-hosted worker; see `docs/implementation/aws-batch.md`."""
    del digest, settings
    raise NotImplementedError(
        "cloud_build runner-image executor is not implemented -- see the "
        "233c-2 TODO in docs/implementation/aws-batch.md"
    )


RUNNER_IMAGE_BUILD_EXECUTORS: dict[str, RunnerImageBuildExecutor] = {
    "beast_ssh": RunnerImageBuildExecutor("beast_ssh", _beast_ssh_build),
    "cloud_build": RunnerImageBuildExecutor(
        "cloud_build", _cloud_build_not_implemented
    ),
}

__all__ = [
    "RUNNER_IMAGE_BUILD_EXECUTORS",
    "RunnerImageBuildExecutor",
    "RunnerImageBuildOutcome",
]
