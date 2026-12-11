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
rather than values. The service channel alone stays on disk for the run, because
each Docker environment reads it as Harbor builds one, and it is unlinked when
Harbor exits.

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
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from ge_cli_core.credential_channel import (
    RoleCredentialChannel,
)
from ge_core.harbor_checks import CHECKS_CONFIG_KEY, CHECKS_JOBS_DIR, REPORT_FILE
from ge_core.harbor_runtime import (
    abandon_launch_intent,
    claim_launch_intent,
    write_child_exit_proof,
    write_launch_intent,
    write_recovery_handle,
)
from ge_core.ports.runner import RunHandle, RunStatus

_PROCESS_GROUP_GRACE_SECONDS = 5.0
_PROCESS_WAIT_POLL_SECONDS = 0.1
_FORWARDED_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


def _harbor_umask() -> int:
    """Keep a stricter umask, but never let Harbor's files be group-writable."""
    current = os.umask(0)
    os.umask(current)
    return current | 0o022


def _load_channel(path: Path | None) -> RoleCredentialChannel:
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
            own = agent_channel.per_agent.get(agent.get("name") or "", {})
            existing.update(own.get("env", {}))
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


def _snapshot_task(config: dict[str, Any]) -> str | None:
    """Copy the job's task tree beside the tail's own Harbor jobs before Harbor starts,
    so check and lint read the bytes the digest names; None when there is no task."""
    tasks = config.get("tasks") or []
    if not tasks or not isinstance(tasks[0], dict) or "path" not in tasks[0]:
        return None
    target = Path(CHECKS_JOBS_DIR, "task").resolve()
    shutil.rmtree(target, ignore_errors=True)
    # Review findings shown invalid: copytree makes the missing harbor-checks/ parent
    # (os.makedirs; the snapshot test starts with none), and a privileged task's service
    # could rewrite this copy but already controls its VM and grader (TM-27, accepted in
    # run-submission.md), so its nop and oracle results already rest on the same trust.
    shutil.copytree(Path(str(tasks[0]["path"])), target, symlinks=True)
    return str(target)


def _launch_checks_tail(
    config: dict[str, Any],
    checks: Any,
    agent_env: RoleCredentialChannel,
    log: Path,
    runtime: tuple[Path, str] | None,
) -> subprocess.Popen[bytes] | None:
    """Start analyze, check and lint on Harbor's finished job in a session of its own,
    named by the runtime record when there is one, so the worker sees and cancels it."""
    from ge_core.pinned_clis import UPDATE_OFF

    tasks = config.get("tasks") or []
    if (
        not isinstance(checks, dict)
        or not all(isinstance(checks.get(k), str) for k in ("agent", "model", "task"))
        or not tasks
        or not isinstance(tasks[0], dict)
        or "jobs_dir" not in config
        or "job_name" not in config
    ):
        return None
    trials = Path(str(config["jobs_dir"])) / str(config["job_name"])
    # Review finding shown invalid: `unset` clears names from a job's agent config,
    # which the tail never reads, and this process inherits `_child_env`'s allowlist
    # (PATH, Docker, two RewardKit selectors, HOME, HF_TOKEN), with no ANTHROPIC_* name.
    env = {**agent_env.env, **UPDATE_OFF.get(checks["agent"], {})}
    command = [
        sys.executable,
        "-m",
        "ge_core.harbor_checks",
        "--task",
        checks["task"],
        "--trials",
        str(trials.resolve()),
        "--jobs-dir",
        str(Path(CHECKS_JOBS_DIR).resolve()),
        "--report",
        str((trials / REPORT_FILE).resolve()),
        "--agent",
        checks["agent"],
        "--model",
        checks["model"],
        "--agent-kwargs",
        # The pick's admitted options, then what a gateway channel needs (its base URL).
        json.dumps({**(checks.get("kwargs") or {}), **agent_env.kwargs}),
    ]
    if runtime is not None:
        # Harbor's record now names an exited group; the tail spends, so it takes over.
        state, run_id = runtime
        write_launch_intent(state, run_id)
        command = [
            sys.executable,
            "-m",
            "ge_core.harbor_runtime",
            "--runtime-state",
            str(state),
            "--run-id",
            run_id,
            "--harbor-bin",
            sys.executable,
            "--",
            *command[1:],
        ]
    with log.open("ab") as stream:
        try:
            tail = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                umask=_harbor_umask(),
            )
        except OSError:
            if runtime is not None:
                abandon_launch_intent(*runtime)
            raise
    assert tail.stdin is not None
    try:
        with tail.stdin:
            tail.stdin.write(json.dumps(env).encode())
    except BrokenPipeError:
        pass  # The tail exited before reading its env; the caller's wait() reaps it.
    return tail


def _write_exit_code(path: Path, code: int) -> None:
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


def _process_group_exists(process: subprocess.Popen[bytes]) -> bool:
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Give the complete Harbor group a bounded graceful shutdown, then kill."""
    _signal_process_group(process, signal.SIGTERM)
    deadline = time.monotonic() + _PROCESS_GROUP_GRACE_SECONDS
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


def main() -> int:
    """Launch Harbor from the channels, supervise it, and record its exit code."""
    import tempfile

    process: subprocess.Popen[bytes] | None = None
    tail: subprocess.Popen[bytes] | None = None
    received_signal: int | None = None

    def forward_signal(signum: int, _frame: object) -> None:
        """Record the first signal; forward every signal to Harbor and the tail."""
        nonlocal received_signal
        if received_signal is None:
            received_signal = signum
        if process is not None:
            _signal_process_group(process, signum)
        if tail is not None:
            _signal_process_group(tail, signum)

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
        assert args.runtime_state is not None
        assert args.runtime_id is not None
        assert args.job_id is not None
        assert args.recovery_handle is not None
        assert args.output_dir is not None
        # The parent published this nonce before spawning us. If recovery already
        # retired or replaced it, this delayed supervisor belongs to an old launch
        # and must exit without touching the new run's fixed-name files.
        if not claim_launch_intent(args.runtime_state, args.runtime_id):
            return 0

        write_recovery_handle(
            args.recovery_handle,
            RunHandle(
                job_id=args.job_id,
                status=RunStatus.RUNNING,
                external_ref=str(os.getpid()),
                output_dir=args.output_dir,
                started_at=datetime.now(UTC),
                launch_nonce=args.runtime_id,
            ),
        )

    read_fd = -1
    write_fd = -1
    runtime_config_dir: Path | None = None

    child_exit_observed = False
    launch_failure_type: str | None = None
    config: dict[str, Any] = {}
    checks: Any = None
    agent_env = RoleCredentialChannel()

    try:
        config = yaml.safe_load(args.config.read_text())
        if not isinstance(config, dict):
            raise ValueError("job config is not a mapping")
        # GE's own step list; Harbor's JobConfig would refuse the unknown key.
        checks = config.pop(CHECKS_CONFIG_KEY, None)
        if isinstance(checks, dict):
            # Trial services may write into the task's environment dir through
            # `${CONTEXT_DIR}` binds, so the tail reads a copy taken before Harbor runs.
            checks = {**checks, "task": _snapshot_task(config)}
        agent_env = _load_channel(args.agent_channel)
        verifier_env = _load_channel(args.verifier_channel)
        # A checks job's agent credential is the tail's: nop and oracle need none, and
        # the oracle runs the task author's own solution.
        _inject_channels(
            config,
            RoleCredentialChannel() if checks is not None else agent_env,
            verifier_env,
        )
        payload = yaml.safe_dump(config, sort_keys=True).encode()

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
                    assert args.runtime_state is not None
                    assert args.runtime_id is not None
                    assert args.plugin is not None
                    assert args.plugin_state is not None
                    # Publish before Popen: after this boundary, a killed
                    # supervisor cannot prove whether the wrapper is merely
                    # delayed or already executing Harbor. The wrapper atomically
                    # replaces this intent with its kernel-backed identity.
                    if not claim_launch_intent(args.runtime_state, args.runtime_id):
                        raise RuntimeError(
                            "runtime launch nonce was retired or replaced"
                        )
                    child_command = [
                        sys.executable,
                        "-m",
                        "ge_core.harbor_runtime",
                        "--runtime-state",
                        str(args.runtime_state),
                        "--run-id",
                        args.runtime_id,
                        "--harbor-bin",
                        str(args.harbor_bin),
                        "--",
                        "run",
                        "-c",
                        str(runtime_config),
                        "--yes",
                        "--plugin",
                        args.plugin,
                        "--plugin-kwarg",
                        f"state_path={args.plugin_state}",
                    ]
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
                    umask=_harbor_umask(),
                )
                if received_signal is not None:
                    _signal_process_group(process, received_signal)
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
            # Never retain exception text: parser and OS errors can echo the YAML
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
            assert args.plugin_state is not None
            assert args.runtime_state is not None
            assert args.runtime_id is not None
            assert args.job_id is not None
            with contextlib.suppress(OSError, UnicodeError, ValueError):
                write_child_exit_proof(
                    args.plugin_state / "child-exit.json",
                    runtime_state_path=args.runtime_state,
                    run_id=args.runtime_id,
                    platform_job_id=args.job_id,
                    child_pid=process.pid,
                    exit_code=process.returncode,
                )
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
        try:
            tail = _launch_checks_tail(
                config,
                checks,
                agent_env,
                args.log,
                None if args.ephemeral else (args.runtime_state, args.runtime_id),
            )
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
            # static, and a cancel signals this process group, so the wait ends.
            tail.wait()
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
