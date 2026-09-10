"""233c-2: build the batch-runner image on demand; the executor setting keys
`RUNNER_IMAGE_BUILD_EXECUTORS` (data, never an if-chain)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from ge_core.config import Settings
from ge_core.gcp_batch.manifest import manifest_schema_hash
from ge_core.runner_contract import repo_root, runner_contract_digest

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
    build: Callable[[str, Settings, str], Awaitable[RunnerImageBuildOutcome]]


def _parse_registry_and_repository(runner_image: str | None) -> tuple[str, str] | None:
    """Registry (before the last `/`) and bare repository (last segment,
    tag/digest stripped) -- finding 9: never assumes a `/batch-runner` path."""
    if not runner_image or "/" not in runner_image:
        return None
    registry, _, tail = runner_image.rpartition("/")
    repository = tail.split("@", 1)[0].split(":", 1)[0]
    if not registry or not repository:
        return None
    return registry, repository


def _aws_image_reference(settings: Settings) -> str | None:
    images = [r.runner_image for r in settings.awsbatch.regions if r.enabled]
    repositories = {_parse_registry_and_repository(image) for image in images}
    if len(repositories) > 1:
        raise ValueError(
            "automatic AWS runner builds require one shared runner repository"
        )
    return images[0] if images else None


_RUNNER_IMAGE_SETTING_NAMES = {
    "gcpbatch": "GE_GCPBATCH__RUNNER_IMAGE",
    "awsbatch": "GE_AWSBATCH regions[].runner_image",
}


_RUNNER_IMAGE_REFERENCES: dict[str, Callable[[Settings], str | None]] = {
    "gcpbatch": lambda settings: settings.gcpbatch.runner_image,
    "awsbatch": _aws_image_reference,
}


def runner_image_reference(settings: Settings, provider: str) -> str | None:
    return _RUNNER_IMAGE_REFERENCES[provider](settings)


def valid_build_reference(reference: str, configured: str | None) -> bool:
    return bool(re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", reference)) and (
        _parse_registry_and_repository(reference)
        == _parse_registry_and_repository(configured)
    )


def _parse_tag(runner_image: str | None) -> str | None:
    """The configured tag (`repo:tag`); None for a digest-pinned or bare reference."""
    if not runner_image or "@" in runner_image:
        return None
    tail = runner_image.rpartition("/")[2]
    return tail.partition(":")[2] or None


def _parse_pushed_digest(stdout: str) -> str | None:
    """`scripts/build_batch_runner_image.py` prints `pushed <ref>` as its last
    line on a successful push (its own `main()`) -- the sole contract parsed here."""
    for line in reversed(stdout.strip().splitlines()):
        if line.startswith(_PUSHED_PREFIX):
            return line[len(_PUSHED_PREFIX) :].strip()
    return None


def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """SIGKILL the group started with `start_new_session`; fall back to the leader."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        process.kill()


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
        start_new_session=True,  # own process group: the nested docker build dies too
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_BUILD_TIMEOUT_SECONDS
        )
    except (TimeoutError, asyncio.CancelledError):
        # `wait_for` cancelling `communicate()` never touches the child (round 1).
        _kill_process_group(process)
        await process.wait()
        raise
    return (
        process.returncode or 0,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )


async def _verify_pushed_image(
    reference: str, digest: str, provider: str, env: dict[str, str], cwd: str
) -> str | None:
    command = [
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        reference,
        "--format",
        "{{json .Image.Config}}",
    ]
    code, out, _err = await _run_subprocess(command, env, cwd)
    if code:
        return "published runner image inspection failed"
    try:
        config = json.loads(out)
        labels = config.get("Labels", {})
        if (
            labels.get("ge.runner_contract") != digest
            or labels.get("ge.manifest_schema") != manifest_schema_hash()
        ):
            return "published runner image does not match the requested contract/schema"
        if config.get("Entrypoint") != ["python", "-m", _RUNNER_ENTRYPOINTS[provider]]:
            return "published runner image has the wrong provider entrypoint"
    except (ValueError, AttributeError, TypeError):
        return "published runner image inspection returned invalid configuration"
    return None


_RUNNER_ENTRYPOINTS = {
    "gcpbatch": "ge_core.gcp_batch.runner",
    "awsbatch": "ge_core.aws_batch.runner",
}


@asynccontextmanager
async def _build_checkout(root: Path) -> AsyncIterator[Path]:
    env = dict(os.environ)
    code, commit, _ = await _run_subprocess(
        ["git", "rev-parse", "HEAD"], env, str(root)
    )
    if code or not re.fullmatch(r"[0-9a-f]{40}", commit.strip()):
        raise ValueError("cannot pin the runner build source revision")
    with tempfile.TemporaryDirectory(prefix="ge-runner-build-") as directory:
        checkout = Path(directory) / "source"
        code, _, _ = await _run_subprocess(
            [
                "git",
                "clone",
                "--quiet",
                "--shared",
                "--no-hardlinks",
                "--no-checkout",
                str(root),
                str(checkout),
            ],
            env,
            str(root),
        )
        if code:
            raise ValueError("cannot create the runner build snapshot")
        code, _, _ = await _run_subprocess(
            ["git", "checkout", "--quiet", "--detach", commit.strip()],
            env,
            str(checkout),
        )
        if code:
            raise ValueError("cannot check out the pinned runner build revision")
        yield checkout


async def _beast_ssh_build(
    digest: str, settings: Settings, provider: str = "gcpbatch"
) -> RunnerImageBuildOutcome:
    root = repo_root()
    if root is None:
        return RunnerImageBuildOutcome(
            argv=[], env_keys=[], error="no checkout available to build from"
        )
    current_digest = runner_contract_digest(root)
    if current_digest != digest:
        return RunnerImageBuildOutcome(
            argv=[],
            env_keys=[],
            error=f"checkout contract {current_digest} != requested {digest}",
        )
    try:
        async with _build_checkout(root) as checkout:
            return await _build_beast_snapshot(digest, settings, provider, checkout)
    except (OSError, ValueError, TimeoutError) as exc:
        return RunnerImageBuildOutcome(
            argv=[], env_keys=[], error=f"{type(exc).__name__}: {exc}"
        )


async def _build_beast_snapshot(
    digest: str, settings: Settings, provider: str, root: Path
) -> RunnerImageBuildOutcome:
    # Finding 3: this checkout must produce the row's requested digest,
    # never silently bake whatever the checkout happens to be.
    try:
        checkout_digest = runner_contract_digest(root)
    except OSError as exc:
        return RunnerImageBuildOutcome(
            argv=[],
            env_keys=[],
            error=f"cannot verify checkout contract: {exc}",
        )
    if checkout_digest != digest:
        return RunnerImageBuildOutcome(
            argv=[],
            env_keys=[],
            error=f"checkout contract {checkout_digest} != requested {digest}",
        )
    try:
        reference = runner_image_reference(settings, provider)
    except ValueError as exc:
        return RunnerImageBuildOutcome(argv=[], env_keys=[], error=str(exc))
    parsed = _parse_registry_and_repository(reference)
    if parsed is None:
        return RunnerImageBuildOutcome(
            argv=[],
            env_keys=[],
            error=(
                f"{_RUNNER_IMAGE_SETTING_NAMES[provider]} is unset or has no registry: "
                f"{reference!r}"
            ),
        )
    registry, repository = parsed
    argv = [
        "uv",
        "run",
        "python",
        _BUILD_SCRIPT,
        "--registry",
        registry,
        "--repository",
        repository,
    ]
    argv += ["--provider", provider]
    tag = _parse_tag(reference)
    if tag is not None:  # round 4: publish the configured tag, not the script default
        argv += ["--image-version", tag]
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
    if not valid_build_reference(pushed, reference):
        return RunnerImageBuildOutcome(
            argv=argv,
            env_keys=["DOCKER_HOST"],
            error="build returned an invalid or foreign image digest",
        )
    verification_error = await _verify_pushed_image(
        pushed, digest, provider, build_env, str(root)
    )
    if verification_error:
        return RunnerImageBuildOutcome(
            argv=argv, env_keys=["DOCKER_HOST"], error=verification_error
        )
    if runner_contract_digest(root) != digest:
        return RunnerImageBuildOutcome(
            argv=argv,
            env_keys=["DOCKER_HOST"],
            error="checkout contract changed during build",
        )
    return RunnerImageBuildOutcome(
        argv=argv, env_keys=["DOCKER_HOST"], pushed_digest=pushed
    )


async def _cloud_build_not_implemented(
    digest: str, settings: Settings, provider: str = "gcpbatch"
) -> RunnerImageBuildOutcome:
    """TODO (233c-2): a Cloud Build step + Artifact Registry push for a
    GCP-hosted worker; see `docs/implementation/aws-batch.md`."""
    del digest, settings, provider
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
