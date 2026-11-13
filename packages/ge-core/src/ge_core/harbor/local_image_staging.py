"""Stage a job's frozen digest-pinned images into the local Docker daemon
before Harbor starts, so a bare `docker_image` tag never falls back to Docker Hub."""

from __future__ import annotations

import functools
import json
import logging
import platform as _platform
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ge_core.harbor.image_sources import ImageSourceError
from ge_core.harbor.source_approval import image_digest, pinned_image
from ge_core.models.sandbox_images import (
    CENTRAL_REGISTRY_PLATFORM,
    CENTRAL_REPOSITORY,
    require_registry_digest,
)

Runner = Callable[..., subprocess.CompletedProcess[str]]
logger = logging.getLogger(__name__)


class LocalImageUnavailable(RuntimeError):
    """The daemon lacks a frozen image and it could not be staged from the registry."""


class ImagePlatformUnavailable(LocalImageUnavailable):
    """The image has no platform this host can run, natively or under emulation."""


def validate_digest_aliases(images: Mapping[str, str]) -> None:
    """Refuse a repository digest alias or target that names no valid digest. The two
    may differ: a pinned multi-arch index and its amd64 manifest are one image."""
    for local, remote in images.items():
        if "@" not in local:
            continue
        try:
            pinned_image(local)
            pinned_image(remote)
        except ImageSourceError as exc:
            raise LocalImageUnavailable(
                f"image alias {local!r} or its target {remote!r} has an invalid digest"
            ) from exc


_ARCH = {"x86_64": "amd64", "aarch64": "arm64", "x86-64": "amd64"}


def _os_arch(os_name: str, arch: str) -> str:
    """`os/arch` with Docker's and uname's architecture spellings made one."""
    return f"{os_name.lower()}/{_ARCH.get(arch.lower(), arch.lower())}"


def platform_os_arch(platform: str) -> str:
    """A Compose `platform` value as the `os/arch` the daemon reports: its variant
    (`/v8`) dropped and its architecture spelling made Docker's."""
    os_name, _, rest = platform.partition("/")
    return _os_arch(os_name, rest.partition("/")[0])


_HOST_PLATFORM_LOCK = threading.Lock()


def host_platform() -> str:
    """The Docker daemon's platform from `docker info`, else this process's machine
    type (which a Rosetta-translated interpreter would misreport). Threads that ask
    together run the one probe; the lock is what stops them each spawning it."""
    with _HOST_PLATFORM_LOCK:
        return _cached_host_platform()


@functools.lru_cache(maxsize=1)
def _cached_host_platform() -> str:
    """The probe behind `host_platform`, run once per process under its lock."""
    try:
        out = subprocess.run(
            ["docker", "info", "--format", "{{.OSType}}/{{.Architecture}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        os_name, _, arch = out.stdout.strip().partition("/")
        if out.returncode == 0 and os_name and arch:
            return _os_arch(os_name, arch)
    except (OSError, subprocess.SubprocessError):
        pass
    return _os_arch("linux", _platform.machine() or "x86_64")


def manifest_platforms(raw: str) -> list[str] | None:
    """The `os/arch` of every image in an OCI index or manifest list, leaving out
    attestation entries (`unknown/unknown`); None when it is not an index."""
    # `command` output merges stderr, so a warning can precede the JSON.
    start = raw.find("{")
    try:
        document, _ = (
            json.JSONDecoder().raw_decode(raw, start) if start >= 0 else (None, 0)
        )
    except ValueError:
        return None
    manifests = document.get("manifests") if isinstance(document, dict) else None
    if not isinstance(manifests, list):
        return None
    found: list[str] = []
    for entry in manifests:
        info = entry.get("platform") if isinstance(entry, dict) else None
        if not isinstance(info, dict):
            continue
        os_name, arch = str(info.get("os", "")), str(info.get("architecture", ""))
        if not os_name or not arch or "unknown" in (os_name, arch):
            continue
        found.append(_os_arch(os_name, arch))
    return list(dict.fromkeys(found))


def image_config_platforms(raw: str) -> list[str]:
    """The platforms in `buildx imagetools inspect --format '{{json .Image}}'`
    output: one image config, or a map of platform to config. Empty if unreadable."""
    start = raw.find("{")
    try:
        document, _ = (
            json.JSONDecoder().raw_decode(raw, start) if start >= 0 else ({}, 0)
        )
    except ValueError:
        return []
    if not isinstance(document, dict):
        return []
    configs = [document] if "architecture" in document else list(document.values())
    return list(
        dict.fromkeys(
            _os_arch(str(c.get("os", "linux")), str(c["architecture"]))
            for c in configs
            if isinstance(c, dict) and c.get("architecture")
        )
    )


def emulated_platforms(buildx_inspect: str) -> set[str]:
    """The platforms the daemon's builder lists as runnable (native and emulated),
    from the `Platforms:` line of `docker buildx inspect`."""
    for line in buildx_inspect.splitlines():
        name, _, value = line.partition(":")
        if name.strip() == "Platforms":
            return {
                "/".join(item.strip().rstrip("*").split("/")[:2])
                for item in value.split(",")
                if "/" in item
            }
    return set()


def choose_platform(
    ref: str, available: Sequence[str], host: str, runnable: set[str]
) -> tuple[str, bool]:
    """The platform to use for `ref` and whether it needs emulation: the host's own
    when the manifest carries it, else a manifest platform the host can emulate."""
    if host in available:
        return host, False
    for candidate in available:
        if candidate in runnable:
            return candidate, True
    raise ImagePlatformUnavailable(
        f"image {ref} is available for {', '.join(available) or 'no usable platform'} "
        f"only; this host is {host} and cannot run it"
        + (
            f" (emulation available for: {', '.join(sorted(runnable))})"
            if runnable
            else " (no emulation is enabled; turn on Rosetta or QEMU in Docker Desktop)"
        )
    )


def emulation_notice(ref: str, platform: str, host: str) -> str:
    """The one message every emulated step logs."""
    return f"image {ref} is {platform} only; running under emulation on {host}"


def _runnable(*, run: Runner) -> set[str]:
    """Platforms the local daemon's `default` builder runs; a failed probe is its own
    error, not "no emulation"."""
    out = _run(["docker", "buildx", "inspect", "default"], run=run, timeout=60)
    if out.returncode != 0:
        detail = (out.stderr or out.stdout).strip()
        raise LocalImageUnavailable(f"reading the builder's platforms failed: {detail}")
    return emulated_platforms(out.stdout)


def _target_platform(
    remote: str, client: list[str], host: str, *, run: Runner
) -> str | None:
    """The platform to pull `remote` for, from its manifest; no lookup on the
    central platform's own host, None for a single-image manifest."""
    if host == CENTRAL_REGISTRY_PLATFORM:
        return CENTRAL_REGISTRY_PLATFORM
    inspected = _run([*client, "manifest", "inspect", remote], run=run, timeout=120)
    if inspected.returncode != 0:
        detail = (inspected.stderr or inspected.stdout).strip()
        raise LocalImageUnavailable(
            f"reading the manifest of {remote} failed: {detail}"
        )
    available = manifest_platforms(inspected.stdout)
    if available is None:
        return None
    chosen, emulated = choose_platform(
        remote, available, host, _runnable(run=run) if host not in available else set()
    )
    if emulated:
        logger.warning(emulation_notice(remote, chosen, host))
    return chosen


def local_image_platforms(
    refs: Sequence[str], *, run: Runner = subprocess.run
) -> dict[str, str]:
    """`ref -> os/arch` of each staged image the daemon holds, native or not, so a
    build or run step can intersect them; unreadable images are left out."""
    found: dict[str, str] = {}
    for ref in dict.fromkeys(refs):
        out = _inspect(ref, run=run)
        local = out.stdout.strip().partition(" ")[0]
        if out.returncode == 0 and local:
            found[ref] = local
    return found


def _verb(argv: Sequence[str]) -> str:
    rest = [a for a in argv[1:] if a != "--config"]
    return rest[1] if argv[1] == "--config" and len(rest) > 1 else rest[0]


def _run(
    argv: Sequence[str], *, run: Runner, timeout: float, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Every Docker failure mode is one worker-classified `LocalImageUnavailable`,
    so a stalled pull or a missing binary never nacks as retryable transport."""
    try:
        return run(
            list(argv),
            input=input,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise LocalImageUnavailable(
            f"docker {_verb(argv)} timed out after {timeout:g}s: {argv[-1]}"
        ) from exc
    except OSError as exc:
        raise LocalImageUnavailable(
            f"docker {_verb(argv)} could not run: {exc}"
        ) from exc


def _login(docker: list[str], *, host: str, token_path: Path, run: Runner) -> None:
    """Worker-owned registry login into a private config dir; tasks never see it."""
    try:
        token = token_path.read_text().strip()
    except OSError as exc:
        raise LocalImageUnavailable(f"registry token unreadable: {exc}") from exc
    result = _run(
        [*docker, "login", "--username", "oauth2accesstoken", "--password-stdin", host],
        run=run,
        timeout=60,
        input=token,
    )
    if result.returncode != 0:
        raise LocalImageUnavailable(
            f"registry login to {host} failed: {result.stderr.strip()}"
        )


def _inspect(local: str, *, run: Runner) -> subprocess.CompletedProcess[str]:
    """`<os>/<arch> <RepoDigests JSON>` for a local image name."""
    return _run(
        [
            "docker",
            "image",
            "inspect",
            local,
            "--format",
            "{{.Os}}/{{.Architecture}} {{json .RepoDigests}}",
        ],
        run=run,
        timeout=60,
    )


def _carries(
    inspected: subprocess.CompletedProcess[str],
    remote: str,
    ok_platform: Callable[[str], bool] = lambda p: p == CENTRAL_REGISTRY_PLATFORM,
) -> bool:
    """Whether an inspect result is `remote`'s exact repository@digest on a platform
    `ok_platform` accepts (Docker may record docker.io under a familiar name)."""
    platform, _, recorded = inspected.stdout.strip().partition(" ")
    try:
        carried = {pinned_image(entry) for entry in json.loads(recorded) or []}
        wanted = pinned_image(remote)
    except (ValueError, TypeError, ImageSourceError):
        return False
    return inspected.returncode == 0 and ok_platform(platform) and wanted in carried


def _present(local: str, remote: str, *, run: Runner, host: str) -> bool:
    """The local tag already is the frozen `repository@digest` on the host's platform.
    A cached variant for another platform is pulled again, so a native one wins."""
    return _carries(_inspect(local, run=run), remote, lambda p: p == host)


def _is_central(remote: str, repository: str) -> bool:
    """Central refs keep the trusted path; any other ref must be digest-pinned."""
    try:
        require_registry_digest(remote, repository)
        return True
    except ValueError:
        pass
    try:
        image_digest(remote)
    except ImageSourceError as exc:
        raise LocalImageUnavailable(f"image {remote!r} is not digest-pinned") from exc
    return False


def _verify_pulled(
    local: str, remote: str, platform: str | None, *, run: Runner, host: str
) -> None:
    """Fail closed unless `local` is now `remote`'s exact repository@digest,
    for the platform it was pulled for."""
    inspected = _inspect(local, run=run)
    if platform is None:
        # Probe the builder only when the image is not on the host's own platform.
        if _carries(inspected, remote, lambda p: p == host):
            return
        runnable = _runnable(run=run)
        accept = lambda p: p in runnable  # noqa: E731
    else:
        accept = lambda p: p == platform  # noqa: E731
    if not _carries(inspected, remote, accept):
        found = inspected.stdout.strip() or inspected.stderr.strip()
        raise LocalImageUnavailable(
            f"{local}: pulled image does not carry {remote} ({found})"
        )


def stage_local_images(
    images: Mapping[str, str],
    *,
    run: Runner = subprocess.run,
    repository: str = CENTRAL_REPOSITORY,
    registry_host: str | None = None,
    registry_token_path: str | None = None,
    host: str | None = None,
) -> list[str]:
    """Pull and tag each `local -> registry@digest` pair the daemon lacks, for the
    host platform or one it emulates (else refused); non-central pulls are verified."""
    validate_digest_aliases(images)
    host = host or host_platform()
    central = {remote: _is_central(remote, repository) for remote in images.values()}
    wanted = [
        (local, remote)
        for local, remote in sorted(images.items())
        if not _present(remote if "@" in local else local, remote, run=run, host=host)
    ]
    if not wanted:
        return []
    staged: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ge-local-registry-") as config_dir:
        docker = ["docker"]
        token = Path(registry_token_path) if registry_token_path else None
        if (
            registry_host
            and token is not None
            and token.is_file()
            and any(central[remote] for _, remote in wanted)
        ):
            docker = ["docker", "--config", config_dir]
            _login(docker, host=registry_host, token_path=token, run=run)
        for local, remote in wanted:
            # The worker's registry token is for the central repository only.
            client = docker if central[remote] else ["docker"]
            platform = _target_platform(remote, client, host, run=run)
            pulled = _run(
                [
                    *client,
                    "pull",
                    "--quiet",
                    *(["--platform", platform] if platform else []),
                    remote,
                ],
                run=run,
                timeout=1800,
            )
            if pulled.returncode != 0:
                detail = (pulled.stderr or pulled.stdout).strip()
                raise LocalImageUnavailable(
                    f"{local}: pull of {remote} from its registry failed: {detail}"
                )
            # Docker cannot tag a digest alias; Harbor resolves it to `remote`.
            if "@" not in local and local != remote:
                tagged = _run([*client, "tag", remote, local], run=run, timeout=60)
                if tagged.returncode != 0:
                    raise LocalImageUnavailable(
                        f"{local}: tagging {remote} failed: {tagged.stderr.strip()}"
                    )
            if not central[remote] or platform is None:
                _verify_pulled(
                    remote if "@" in local else local,
                    remote,
                    platform,
                    run=run,
                    host=host,
                )
            staged.append(local)
    return staged


def frozen_images(environment_kwargs: Mapping[str, Any]) -> dict[str, str]:
    """The `images` mapping a job froze at submit, or empty."""
    images = environment_kwargs.get("images") or {}
    frozen = {str(k): str(v) for k, v in images.items()}
    validate_digest_aliases(frozen)
    return frozen


__all__ = [
    "ImagePlatformUnavailable",
    "LocalImageUnavailable",
    "choose_platform",
    "frozen_images",
    "host_platform",
    "image_config_platforms",
    "local_image_platforms",
    "manifest_platforms",
    "stage_local_images",
    "validate_digest_aliases",
]
