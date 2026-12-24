"""The worker's Harbor supervisor: `ge_cli_core.harbor.supervisor` with the worker's
YAML job files, durable launch record and Harbor-checks tail as its `Platform`."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from ge_cli_core.credential_channel import RoleCredentialChannel
from ge_cli_core.harbor import supervisor
from ge_core.harbor_checks import CHECKS_CONFIG_KEY, CHECKS_JOBS_DIR, REPORT_FILE
from ge_core.harbor_runtime import (
    abandon_launch_intent,
    claim_launch_intent,
    write_child_exit_proof,
    write_launch_intent,
    write_recovery_handle,
)
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.process_identity import process_start_identity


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
                umask=supervisor.harbor_umask(),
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


class _Worker:
    """The worker's `supervisor.Platform`: `job.yaml`, the durable record a recovering
    worker reads, and the checks tail."""

    def load_config(self, text: str) -> Any:
        """Read the worker's YAML job config."""
        return yaml.safe_load(text)

    def dump_config(self, config: dict[str, Any]) -> bytes:
        """Write the YAML Harbor reads from its `.runtime-job.yaml` link."""
        return yaml.safe_dump(config, sort_keys=True).encode()

    def begin(self, args: argparse.Namespace) -> bool:
        """Claim this launch's nonce and publish its recovery handle."""
        assert args.runtime_state is not None
        assert args.runtime_id is not None
        assert args.job_id is not None
        assert args.recovery_handle is not None
        assert args.output_dir is not None
        # The parent published this nonce before spawning us. If recovery already
        # retired or replaced it, this delayed supervisor belongs to an old launch
        # and must exit without touching the new run's fixed-name files.
        if not claim_launch_intent(args.runtime_state, args.runtime_id):
            return False

        write_recovery_handle(
            args.recovery_handle,
            RunHandle(
                job_id=args.job_id,
                status=RunStatus.RUNNING,
                external_ref=str(os.getpid()),
                supervisor_start_identity=process_start_identity(os.getpid()),
                output_dir=args.output_dir,
                started_at=datetime.now(UTC),
                launch_nonce=args.runtime_id,
            ),
        )
        return True

    def take_checks(self, config: dict[str, Any]) -> Any:
        """Pop GE's checks steps; Harbor's JobConfig would refuse the unknown key."""
        checks = config.pop(CHECKS_CONFIG_KEY, None)
        if isinstance(checks, dict):
            # Trial services may write into the task's environment dir through
            # `${CONTEXT_DIR}` binds, so the tail reads a copy taken before Harbor runs.
            checks = {**checks, "task": _snapshot_task(config)}
        return checks

    def child_command(
        self, args: argparse.Namespace, runtime_config: Path
    ) -> list[str]:
        """Claim the nonce again, then run Harbor under the runtime wrapper."""
        assert args.runtime_state is not None
        assert args.runtime_id is not None
        assert args.plugin is not None
        assert args.plugin_state is not None
        # Publish before Popen: after this boundary, a killed
        # supervisor cannot prove whether the wrapper is merely
        # delayed or already executing Harbor. The wrapper atomically
        # replaces this intent with its kernel-backed identity.
        if not claim_launch_intent(args.runtime_state, args.runtime_id):
            raise RuntimeError("runtime launch nonce was retired or replaced")
        return [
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

    def seal(self, args: argparse.Namespace, process: subprocess.Popen[bytes]) -> None:
        """Seal the wrapper's identity and Harbor's observed return code."""
        assert args.plugin_state is not None
        assert args.runtime_state is not None
        assert args.runtime_id is not None
        assert args.job_id is not None
        assert process.returncode is not None
        with contextlib.suppress(OSError, UnicodeError, ValueError):
            write_child_exit_proof(
                args.plugin_state / "child-exit.json",
                runtime_state_path=args.runtime_state,
                run_id=args.runtime_id,
                platform_job_id=args.job_id,
                child_pid=process.pid,
                exit_code=process.returncode,
            )

    def start_tail(
        self,
        config: dict[str, Any],
        checks: Any,
        agent_env: RoleCredentialChannel,
        args: argparse.Namespace,
    ) -> subprocess.Popen[bytes] | None:
        """Start the checks tail, under the runtime record on a durable launch."""
        return _launch_checks_tail(
            config,
            checks,
            agent_env,
            args.log,
            None if args.ephemeral else (args.runtime_state, args.runtime_id),
        )


def main() -> int:
    """Supervise one worker launch of Harbor."""
    return supervisor.main(_Worker())


if __name__ == "__main__":
    raise SystemExit(main())
