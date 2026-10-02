"""Execute source-selected code on the separate, keyless Docker build host."""

from __future__ import annotations

import ipaddress
import re
import shlex
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from temporalio.exceptions import ApplicationError

from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import RunnerPublicationConfigurationError


def remote_target(host: str | None) -> tuple[str, list[str], int | None]:
    """Require a literal remote SSH target, never the signer host's local daemon."""
    parsed = urlsplit(host or "")
    name = parsed.hostname or ""
    local = {
        "localhost",
        socket.gethostname().rstrip(".").casefold(),
        socket.getfqdn().rstrip(".").casefold(),
    }
    address = None
    try:
        address = ipaddress.ip_address(name.rstrip("."))
    except ValueError:
        with suppress(OSError):
            address = ipaddress.IPv4Address(socket.inet_aton(name.rstrip(".")))
    if address is not None:
        name = str(address)
    local_address = (
        address.ipv4_mapped or address
        if isinstance(address, ipaddress.IPv6Address)
        else address
    )
    forbidden_address = local_address is not None and (
        local_address.is_loopback or local_address.is_unspecified
    )
    if (
        parsed.scheme != "ssh"
        or not name
        or name.rstrip(".").casefold() in local
        or forbidden_address
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or not re.fullmatch(r"[A-Za-z0-9_.:-]+", name)
        or (parsed.username and not re.fullmatch(r"[A-Za-z0-9_.-]+", parsed.username))
    ):
        raise RunnerPublicationConfigurationError(
            "runner signing requires a separate remote SSH build host"
        )
    target = (parsed.username + "@" if parsed.username else "") + (
        "[" + name + "]" if ":" in name else name
    )
    options = [
        "-F",
        "/dev/null",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
    ]
    return target, options, parsed.port


async def remote_build(
    request: RunnerImageRequest,
    checkout: Path,
    env: dict[str, str],
    run: Callable[..., Awaitable[tuple[int, str, str]]],
) -> str:
    """Transfer Git objects; all uv and dependency backends run remotely."""
    target, options, port = remote_target(env.get("DOCKER_HOST"))
    ssh = ["ssh", *options, *(["-p", str(port)] if port else []), target]
    scp = ["scp", *options, *(["-P", str(port)] if port else [])]
    bundle = checkout.parent / "source.bundle"
    code, _, _ = await run(
        ["git", "bundle", "create", str(bundle), "HEAD"], cwd=checkout, env=env
    )
    if code:
        raise RuntimeError("authorized runner source bundle failed")
    code, scratch, _ = await run(
        [*ssh, "umask 077; mktemp -d /var/cache/ge-runner-builds/ge-source.XXXXXXXX"],
        cwd=checkout,
        env=env,
    )
    scratch = scratch.strip()
    if code or not re.fullmatch(
        r"/var/cache/ge-runner-builds/ge-source\.[A-Za-z0-9]+", scratch
    ):
        raise RuntimeError("remote runner scratch allocation failed")
    try:
        code, _, _ = await run(
            [*scp, str(bundle), target + ":" + scratch + "/source.bundle"],
            cwd=checkout,
            env=env,
        )
        if code:
            raise RuntimeError("authorized runner source transfer failed")
        registry, repository = request.repository.rsplit("/", 1)
        probe = (
            "from ge_core.runner_contract import runner_contract_digest; "
            "print(runner_contract_digest())"
        )
        build = shlex.join(
            [
                "uv",
                "run",
                "--frozen",
                "python",
                "scripts/build_batch_runner_image.py",
                "--registry",
                registry,
                "--repository",
                repository,
                "--provider",
                request.provider,
                "--image-version",
                request.tag.rsplit(":", 1)[1],
            ]
        )
        clean_env = (
            'env -i HOME="$HOME" '
            'PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" '
            "UV_CACHE_DIR="
            + shlex.quote(scratch + "/uv-cache")
            + " TMPDIR="
            + shlex.quote(scratch + "/tmp")
            + ' DOCKER_CONFIG="$HOME/.docker" '
            "DOCKER_CONTEXT=default DOCKER_HOST=unix:///var/run/docker.sock "
        )
        setup = (
            "set -eu; umask 077; cd " + shlex.quote(scratch) + "; "
            "mkdir -m 700 tmp; git clone --quiet source.bundle source; cd source; "
            "git checkout --quiet --detach "
            + shlex.quote(request.source_commit)
            + '; test "$(git rev-parse HEAD)" = '
            + shlex.quote(request.source_commit)
            + "; exec "
            + clean_env
            + "uv run --frozen python -c "
            + shlex.quote(probe)
        )
        code, out, _ = await run([*ssh, setup], cwd=checkout, env=env)
        if code == 0 and out.strip() != request.contract:
            raise ApplicationError(
                "committed runner toolchain differs from the request",
                non_retryable=True,
            )
        if code:
            raise RuntimeError("remote runner image build failed")
        code, out, _ = await run(
            [
                *ssh,
                "set -eu; cd "
                + shlex.quote(scratch + "/source")
                + "; exec "
                + clean_env
                + build,
            ],
            cwd=checkout,
            env=env,
        )
        if code:
            raise RuntimeError("remote runner image build failed")
        return out
    finally:
        with suppress(Exception):
            await run(
                [*ssh, "rm -rf -- " + shlex.quote(scratch)], cwd=checkout, env=env
            )
