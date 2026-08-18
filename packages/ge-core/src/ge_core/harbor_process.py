"""Launch Harbor with role-scoped credentials carried over a one-shot pipe.

The worker must not put credentials in Harbor's ambient environment: task
authors control ``[environment.env]`` and ``[verifier.env]`` interpolation.
Putting values directly on ``--ae``/``--ve`` fixes that phase boundary but
exposes the values in the process argv to every process running as the worker
user. It also fails for large or newline-bearing Codex auth JSON near the OS
argument-size limit. This wrapper keeps argv to owner-only file *paths*, reads
and unlinks the short-lived channel files, then gives Harbor an in-memory YAML
config through an inherited pipe. Harbor's own persisted ``config.json``
applies its sensitive environment serializer, so it records placeholders
rather than values.

The worker OS account remains a trust boundary: another process running as
that same account can inspect this process's memory or race to read an
owner-only channel before unlink. Role isolation protects submitted tasks and
containers; it is not intended to sandbox mutually hostile worker daemons
sharing one Unix identity.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import yaml


def _load_channel(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        value = json.loads(path.read_text())
    finally:
        path.unlink(missing_ok=True)
    if not isinstance(value, dict) or not all(
        isinstance(name, str) and isinstance(secret, str)
        for name, secret in value.items()
    ):
        raise ValueError("credential channel is not a string mapping")
    return value


def _inject_channels(
    config: dict[str, Any], agent_env: dict[str, str], verifier_env: dict[str, str]
) -> None:
    agents = config.get("agents")
    if not isinstance(agents, list) or not agents:
        raise ValueError("job config has no agent entries")
    for agent in agents:
        if not isinstance(agent, dict):
            raise ValueError("job config agent is not a mapping")
        existing = agent.setdefault("env", {})
        if not isinstance(existing, dict):
            raise ValueError("job config agent env is not a mapping")
        existing.update(agent_env)

    verifier = config.setdefault("verifier", {})
    if not isinstance(verifier, dict):
        raise ValueError("job config verifier is not a mapping")
    existing_verifier_env = verifier.setdefault("env", {})
    if not isinstance(existing_verifier_env, dict):
        raise ValueError("job config verifier env is not a mapping")
    existing_verifier_env.update(verifier_env)


def _write_exit_code(path: Path, code: int) -> None:
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(str(code))
    os.replace(staged, path)


def _signal_process_group(process: subprocess.Popen[bytes], signum: int) -> None:
    """Signal Harbor and every child it started, never the supervisor itself."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(process.pid), signum)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--harbor-bin", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--agent-channel", type=Path)
    parser.add_argument("--verifier-channel", type=Path)
    parser.add_argument("--runtime-config", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--exit-code", type=Path, required=True)
    args = parser.parse_args()

    process: subprocess.Popen[bytes] | None = None
    read_fd = -1
    write_fd = -1

    def forward_signal(signum: int, _frame: object) -> None:
        if process is not None:
            _signal_process_group(process, signum)
        raise SystemExit(128 + signum)

    for forwarded in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(forwarded, forward_signal)

    try:
        config = yaml.safe_load(args.config.read_text())
        if not isinstance(config, dict):
            raise ValueError("job config is not a mapping")
        agent_env = _load_channel(args.agent_channel)
        verifier_env = _load_channel(args.verifier_channel)
        _inject_channels(config, agent_env, verifier_env)
        payload = yaml.safe_dump(config, sort_keys=True).encode()

        read_fd, write_fd = os.pipe()
        args.runtime_config.unlink(missing_ok=True)
        args.runtime_config.symlink_to(f"/dev/fd/{read_fd}")
        with args.log.open("ab") as log:
            process = subprocess.Popen(
                [
                    str(args.harbor_bin),
                    "run",
                    "-c",
                    str(args.runtime_config),
                    "--yes",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                pass_fds=(read_fd,),
                # Give Harbor its own group so launch failures can terminate
                # its complete child tree without signalling this supervisor.
                start_new_session=True,
            )
            os.close(read_fd)
            read_fd = -1
            with os.fdopen(write_fd, "wb") as stream:
                write_fd = -1
                stream.write(payload)
            # Keep the symlink until Harbor exits. A small payload fits in the
            # pipe before Harbor is scheduled and does not prove it has opened
            # the path; unlinking here raced its delayed config read.
            code = process.wait()
    except Exception as exc:  # noqa: BLE001 -- this is the durable process boundary
        if process is not None:
            _signal_process_group(process, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _signal_process_group(process, signal.SIGKILL)
                process.wait()
        # Never include exception text: parser and OS errors can echo the YAML
        # payload or a credential-bearing value. The type is enough for the
        # worker's durable "harbor exited" status and the focused tests.
        with args.log.open("ab") as log:
            message = f"credential-safe Harbor launch failed: {type(exc).__name__}\n"
            log.write(message.encode())
        code = 1
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        args.runtime_config.unlink(missing_ok=True)
        if args.agent_channel is not None:
            args.agent_channel.unlink(missing_ok=True)
        if args.verifier_channel is not None:
            args.verifier_channel.unlink(missing_ok=True)

    _write_exit_code(args.exit_code, code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
