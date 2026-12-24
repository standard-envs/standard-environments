"""Launch Harbor with role credentials over a one-shot pipe, not argv or environment."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from ge_cli_core.credential_channel import (
    RoleCredentialChannel,
    agent_model_key,
)

# Longest clean-up measured, beast 2026-12-24: 32.5 s for 2 jobs at once at load 21;
# an 11-agent team was gone in 19.8 s. 60 s leaves margin.
PROCESS_GROUP_GRACE_SECONDS = 60.0
_PROCESS_WAIT_POLL_SECONDS = 0.1
# `se` imports this module, and Windows has no SIGHUP.
_FORWARDED_SIGNALS = tuple(
    getattr(signal, name)
    for name in ("SIGHUP", "SIGINT", "SIGTERM")
    if hasattr(signal, name)
)
#: Process groups already asked to stop.
_asked_to_stop: weakref.WeakSet[subprocess.Popen[bytes]] = weakref.WeakSet()


def harbor_umask() -> int:
    """Keep a stricter umask, but never let Harbor's files be group-writable."""
    current = os.umask(0)
    os.umask(current)
    return current | 0o022


class Platform(Protocol):
    """What a worker adds to `main`: its config codec, the durable launch record a
    recovering worker reads, and the Harbor-checks tail; ``se`` launches with none."""

    def load_config(self, text: str) -> Any:
        """Parse the job config file's text."""

    def dump_config(self, config: dict[str, Any]) -> bytes:
        """Serialize the config Harbor reads through the pipe link."""

    def begin(self, args: argparse.Namespace) -> bool:
        """Claim a durable launch and record its handle; False when it was retired."""

    def take_checks(self, config: dict[str, Any]) -> Any:
        """Remove the job's checks steps from ``config``; None when it has none."""

    def child_command(
        self, args: argparse.Namespace, runtime_config: Path
    ) -> list[str]:
        """The durable launch's command: Harbor under the worker's runtime wrapper."""

    def seal(self, args: argparse.Namespace, process: subprocess.Popen[bytes]) -> None:
        """Record a durable launch's observed child exit before any cleanup."""

    def start_tail(
        self,
        config: dict[str, Any],
        checks: Any,
        agent_env: RoleCredentialChannel,
        args: argparse.Namespace,
    ) -> subprocess.Popen[bytes] | None:
        """Start the checks tail on Harbor's finished job; None with nothing to run."""


def _load_channel(path: Path | None) -> RoleCredentialChannel:
    """Read one owner-only channel file, unlinking it even when it is unreadable."""
    if path is None:
        return RoleCredentialChannel()
    try:
        value = json.loads(path.read_text())
    finally:
        path.unlink(missing_ok=True)
    return RoleCredentialChannel.from_payload(value)


def _inject_channels(
    config: dict[str, Any],
    agent_channel: RoleCredentialChannel,
    verifier_channel: RoleCredentialChannel,
) -> None:
    """Put each role's channel into the job config: agents' env and kwargs, the
    verifier's env, with each channel's ``unset`` names removed first."""
    if agent_channel:
        agents = config.get("agents")
        if not isinstance(agents, list) or not agents:
            raise ValueError("job config has no agent entries")
        for agent in agents:
            if not isinstance(agent, dict):
                raise ValueError("job config agent is not a mapping")
            existing = agent.setdefault("env", {})
            if not isinstance(existing, dict):
                raise ValueError("job config agent env is not a mapping")
            for name in agent_channel.unset:
                existing.pop(name, None)
            existing.update(agent_channel.env)
            # An entry's own values (its compaction setting) follow the shared ones.
            name = agent.get("name") or ""
            own = agent_channel.per_agent.get(name, {})
            existing.update(own.get("env", {}))
            if isinstance(model := agent.get("model_name"), str):
                selected = agent_channel.per_agent.get(agent_model_key(name, model), {})
                existing.update(selected.get("env", {}))
            channel_kwargs = {**agent_channel.kwargs, **own.get("kwargs", {})}
            if channel_kwargs:
                kwargs = agent.setdefault("kwargs", {})
                if not isinstance(kwargs, dict):
                    raise ValueError("job config agent kwargs is not a mapping")
                kwargs.update(channel_kwargs)

    if verifier_channel:
        verifier = config.setdefault("verifier", {})
        if not isinstance(verifier, dict):
            raise ValueError("job config verifier is not a mapping")
        existing_verifier_env = verifier.setdefault("env", {})
        if not isinstance(existing_verifier_env, dict):
            raise ValueError("job config verifier env is not a mapping")
        for name in verifier_channel.unset:
            existing_verifier_env.pop(name, None)
        existing_verifier_env.update(verifier_channel.env)
        # A blank never lands on a runner update switch: no task names one as its own
        # env key (all 258 tasks of group b0407d05, one per reference benchmark, read
        # 2026-10-29), so this order cannot unpin a judge CLI.
        existing_verifier_env.update(dict.fromkeys(verifier_channel.blank, ""))


def _write_exit_code(path: Path, code: int) -> None:
    """Publish the exit receipt atomically, so a reader never sees a partial code."""
    staged = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staged.write_text(str(code))
    os.replace(staged, path)


def _final_exit_code(
    code: int, *, received_signal: int | None, child_exit_observed: bool
) -> int:
    """Make cancellation authoritative only until a real child exit is known."""
    if received_signal is not None and not child_exit_observed:
        return 128 + received_signal
    return code


def _poll_process(process: subprocess.Popen[bytes]) -> tuple[int | None, bool]:
    """Poll once while making the signal-vs-exit ordering unambiguous."""
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _FORWARDED_SIGNALS)
    try:
        try:
            code = process.wait(timeout=_PROCESS_WAIT_POLL_SECONDS)
            signal_was_pending = not signal.sigpending().isdisjoint(_FORWARDED_SIGNALS)
            return code, not signal_was_pending
        except subprocess.TimeoutExpired:
            return None, False
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


@contextlib.contextmanager
def hold_forwarded_signals() -> Iterator[None]:
    """Block the forwarded signals on this thread while it starts a supervisor, which
    inherits them blocked until `main` has installed its handlers."""
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _FORWARDED_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _signal_process_group(process: subprocess.Popen[bytes], signum: int) -> None:
    """Signal Harbor and every child it started, never the supervisor itself."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        # Harbor is started as a session leader, so its pid remains the process
        # group id even if the leader exits before one of its descendants.
        os.killpg(process.pid, signum)


def _ask_to_stop(process: subprocess.Popen[bytes], signum: int) -> bool:
    """Send a group its one stop signal, True if sent now: a second one ends Harbor's
    clean-up early, so after it only the SIGKILL at the end of the grace follows."""
    with hold_forwarded_signals():
        if process in _asked_to_stop:
            return False
        _asked_to_stop.add(process)
        _signal_process_group(process, signum)
    return True


def _process_group_exists(process: subprocess.Popen[bytes]) -> bool:
    """Whether any process of Harbor's group remains; a refusal (EPERM) counts."""
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# polling-allowed: sampling _terminate_process_group one-shot kill grace
def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Give the complete Harbor group a bounded graceful shutdown, then kill."""
    _ask_to_stop(process, signal.SIGTERM)
    deadline = time.monotonic() + PROCESS_GROUP_GRACE_SECONDS
    while _process_group_exists(process) and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=min(_PROCESS_WAIT_POLL_SECONDS, remaining))
        if process.poll() is not None:
            time.sleep(min(_PROCESS_WAIT_POLL_SECONDS, max(remaining, 0)))

    if _process_group_exists(process):
        _signal_process_group(process, signal.SIGKILL)
    if process.poll() is None:
        process.wait()


def main(platform: Platform | None = None) -> int:
    """Launch Harbor from the channels, supervise it, and record its exit code;
    ``platform`` is the worker's hooks, and an ephemeral ``se`` launch passes none."""
    import tempfile

    process: subprocess.Popen[bytes] | None = None
    tail: subprocess.Popen[bytes] | None = None
    received_signal: int | None = None

    def forward_signal(signum: int, _frame: object) -> None:
        """Record the first signal and ask Harbor and the tail to stop."""
        nonlocal received_signal
        if received_signal is None:
            received_signal = signum
        if process is not None:
            _ask_to_stop(process, signum)
        if tail is not None and _ask_to_stop(tail, signum):
            # The wait on the tail has no deadline, so its stop arms a one-shot kill.
            stopped = tail
            signal.signal(
                signal.SIGALRM,
                lambda *_: _signal_process_group(stopped, signal.SIGKILL),
            )
            signal.setitimer(signal.ITIMER_REAL, PROCESS_GROUP_GRACE_SECONDS)

    for forwarded in _FORWARDED_SIGNALS:
        signal.signal(forwarded, forward_signal)
    # Deliver a cancel the launcher held (`hold_forwarded_signals`) to the handler
    # before argparse, the launch-intent claim or any other I/O. Review finding shown
    # invalid: unblocking all three is the contract, since a supervisor that keeps them
    # blocked can never forward a cancel or write its receipt.
    signal.pthread_sigmask(signal.SIG_UNBLOCK, _FORWARDED_SIGNALS)

    parser = argparse.ArgumentParser()
    parser.add_argument("--harbor-bin", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--agent-channel", type=Path)
    parser.add_argument("--verifier-channel", type=Path)
    parser.add_argument("--service-channel", type=Path)
    parser.add_argument("--runtime-config", type=Path, required=True)
    parser.add_argument("--ephemeral", action="store_true")
    parser.add_argument("--runtime-state", type=Path)
    parser.add_argument("--runtime-id")
    parser.add_argument("--job-id", type=UUID)
    parser.add_argument("--recovery-handle", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--exit-code", type=Path, required=True)
    parser.add_argument("--plugin")
    parser.add_argument("--plugin-state", type=Path)
    args = parser.parse_args()

    durable_args = (
        args.runtime_state,
        args.runtime_id,
        args.job_id,
        args.recovery_handle,
        args.output_dir,
        args.plugin,
        args.plugin_state,
    )
    if args.ephemeral:
        if any(value is not None for value in durable_args):
            parser.error(
                "durable runtime arguments cannot be combined with --ephemeral"
            )
    elif any(value is None for value in durable_args):
        parser.error("durable runtime arguments are required without --ephemeral")

    if not args.ephemeral:
        # Only the worker launches durably, and it always passes its hooks.
        assert platform is not None
        if not platform.begin(args):
            return 0

    read_fd = -1
    write_fd = -1
    runtime_config_dir: Path | None = None

    child_exit_observed = False
    launch_failure_type: str | None = None
    config: dict[str, Any] = {}
    checks: Any = None
    agent_env = RoleCredentialChannel()

    try:
        text = args.config.read_text()
        # Harbor picks its parser by the link's suffix, so `se` names a `.json` link.
        config = json.loads(text) if platform is None else platform.load_config(text)
        if not isinstance(config, dict):
            raise ValueError("job config is not a mapping")
        checks = None if platform is None else platform.take_checks(config)
        agent_env = _load_channel(args.agent_channel)
        verifier_env = _load_channel(args.verifier_channel)
        # A checks job's agent credential is the tail's: nop and oracle need none, and
        # the oracle runs the task author's own solution.
        _inject_channels(
            config,
            RoleCredentialChannel() if checks is not None else agent_env,
            verifier_env,
        )
        payload = (
            json.dumps(config, sort_keys=True).encode()
            if platform is None
            else platform.dump_config(config)
        )

        read_fd, write_fd = os.pipe()
        args.runtime_config.unlink(missing_ok=True)
        # Keep the pipe link outside job trees observed by recursive native watches.
        # Review: Batch bootstrap already uses OS temp for runtime scratch.
        # The read-only control plane never launches Harbor.
        runtime_config_dir = Path(tempfile.mkdtemp(prefix="ge-harbor-config-"))
        runtime_config = runtime_config_dir / args.runtime_config.name
        runtime_config.symlink_to(f"/dev/fd/{read_fd}")
        if received_signal is not None:
            code = 128 + received_signal
        else:
            log = args.log.open("ab")
            with log:
                if args.ephemeral:
                    child_command = [
                        str(args.harbor_bin),
                        "run",
                        "-c",
                        str(runtime_config),
                        "--yes",
                    ]
                else:
                    assert platform is not None
                    child_command = platform.child_command(args, runtime_config)
                process = subprocess.Popen(
                    child_command,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    pass_fds=(read_fd,),
                    # Give Harbor its own group so launch failures can terminate
                    # its complete child tree without signalling this supervisor.
                    start_new_session=True,
                    # The live watcher rejects group-writable Harbor output.
                    # Review finding shown invalid: container-written files keep the
                    # container's umask, which predates this change and is not ours.
                    umask=harbor_umask(),
                )
                if received_signal is not None:
                    _ask_to_stop(process, received_signal)
                os.close(read_fd)
                read_fd = -1
                with os.fdopen(write_fd, "wb") as stream:
                    write_fd = -1
                    stream.write(payload)
                # Keep the symlink until Harbor exits. A small payload fits in the
                # pipe before Harbor is scheduled and does not prove it has opened
                # the path; unlinking here raced its delayed config read.
                while received_signal is None:
                    # Establish an unambiguous boundary: a signal pending while
                    # `wait` observes a real exit is delivered only after
                    # `child_exit_observed` is set. A timeout unblocks first,
                    # letting the handler record and forward cancellation.
                    waited_code, child_exit_observed = _poll_process(process)
                    if child_exit_observed:
                        assert waited_code is not None
                        code = waited_code
                        break
                if received_signal is not None and not child_exit_observed:
                    _terminate_process_group(process)
                    code = 128 + received_signal
    except Exception as exc:  # noqa: BLE001 -- this is the durable process boundary
        if process is not None:
            _terminate_process_group(process)
        if received_signal is not None:
            code = 128 + received_signal
        else:
            # Never retain exception text: parser and OS errors can echo the config
            # payload or a credential-bearing value. Delay even this fixed log
            # until the observed child exit has been sealed below.
            launch_failure_type = type(exc).__name__
            code = 1
    finally:
        # The runtime record was published by the exec wrapper and the Popen
        # leader has now been reaped. Seal that exact identity and observed
        # return code before credential/config cleanup or receipt work.
        if (
            not args.ephemeral
            and child_exit_observed
            and process is not None
            and process.returncode is not None
        ):
            assert platform is not None
            platform.seal(args, process)
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        if runtime_config_dir is not None:
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(runtime_config_dir)
        args.runtime_config.unlink(missing_ok=True)
        if args.agent_channel is not None:
            args.agent_channel.unlink(missing_ok=True)
        if args.verifier_channel is not None:
            args.verifier_channel.unlink(missing_ok=True)
        if args.service_channel is not None:
            args.service_channel.unlink(missing_ok=True)

    if (
        checks is not None
        and child_exit_observed
        and received_signal is None
        and launch_failure_type is None
    ):
        # Only a platform's `take_checks` sets `checks`.
        assert platform is not None
        try:
            tail = platform.start_tail(config, checks, agent_env, args)
        except OSError as exc:
            tail = None
            with args.log.open("ab") as log:
                log.write(
                    f"Harbor checks tail did not start: {type(exc).__name__}\n".encode()
                )
        if tail is not None:
            # A cancel that landed while the tail started found no handle to forward to.
            if received_signal is not None:
                _terminate_process_group(tail)
            # No deadline of its own, by design (review finding): Harbor's analyze and
            # check tasks carry agent (1800 s) and verifier (120 s) timeouts, lint is
            # static, and a cancel ends in SIGKILL after the grace, so the wait ends.
            tail.wait()
            signal.setitimer(signal.ITIMER_REAL, 0)
            if received_signal is not None:
                # Cancelled during the tail: Harbor's exit no longer describes the job.
                _terminate_process_group(tail)
                code = 128 + received_signal

    if launch_failure_type is not None:
        with args.log.open("ab") as log:
            message = f"credential-safe Harbor launch failed: {launch_failure_type}\n"
            log.write(message.encode())

    # A signal can arrive while an exception path is logging a launch failure,
    # after that path already selected exit 1. Cancellation intent remains
    # authoritative until a genuine child exit has been observed; a later
    # signal must not rewrite that completed result.
    code = _final_exit_code(
        code,
        received_signal=received_signal,
        child_exit_observed=child_exit_observed,
    )
    _write_exit_code(args.exit_code, code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
