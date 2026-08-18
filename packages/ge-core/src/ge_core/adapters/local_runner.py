"""Local Harbor runner -- shells out to `harbor run -c <job.yaml> --env docker`.

The whole adapter exists to make a subprocess survivable. `harbor run` is a
process; if our server restarts, the job must not be lost with the connection
that started it (SPEC 8.7 item 1). So three things are on disk before the child
is even running:

    <work_dir>/<job_id>/job.yaml    the JobConfig we handed Harbor
    <work_dir>/<job_id>/handle.json our RunHandle + the pid
    <work_dir>/<job_id>/jobs/...    Harbor's own output, result.json included

`status()` and `collect()` read those files and never consult in-process state,
which is what makes them work after a restart. The child is started in its own
session (`start_new_session=True`) so it is not killed when we exit, and it is
wrapped so its exit code lands in a file -- a pid alone cannot distinguish
"finished" from "died", and pids are reused.

We pin `job_name` and `jobs_dir` in the config we pass Harbor. Harbor defaults
`job_name` to a timestamp, which two jobs starting in the same second would
share; using our `job_id` makes the output path deterministic and collision-free.

The GKE adapter differs only in `--env` and credential plumbing (D12). Nothing
here reimplements scheduling, retries, or pass@k -- those are Harbor's, and
finding them in this file means the seam has slipped (D11).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from ge_core.ports.runner import JobSpec, RunHandle, RunStatus

_HANDLE_FILE = "handle.json"
_CONFIG_FILE = "job.yaml"
_EXIT_CODE_FILE = "exit_code"
_LOG_FILE = "harbor.log"
_JOBS_SUBDIR = "jobs"


class LocalHarborRunner:
    """`JobRunner` backed by a local `harbor` CLI."""

    def __init__(
        self,
        work_dir: Path,
        *,
        harbor_bin: str = "harbor",
        environment: str = "docker",
        n_concurrent_trials: int | None = None,
    ) -> None:
        self._work_dir = Path(work_dir)
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._harbor_bin = harbor_bin
        self._environment = environment
        self._n_concurrent_trials = n_concurrent_trials

    # -- paths -----------------------------------------------------------

    def job_dir(self, job_id: UUID) -> Path:
        return self._work_dir / str(job_id)

    def _harbor_output_dir(self, job_id: UUID) -> Path:
        """Where Harbor writes `result.json`: `<jobs_dir>/<job_name>`."""
        return self.job_dir(job_id) / _JOBS_SUBDIR / str(job_id)

    # -- submit ----------------------------------------------------------

    def _render_config(self, spec: JobSpec) -> dict[str, Any]:
        config = dict(spec.harbor_job_config)
        config["job_name"] = str(spec.job_id)
        config["jobs_dir"] = _JOBS_SUBDIR
        if self._n_concurrent_trials is not None:
            config.setdefault("n_concurrent_trials", self._n_concurrent_trials)
        return config

    def _child_env(self, spec: JobSpec) -> dict[str, str]:
        env = dict(os.environ)
        env.update(spec.extra_env)
        if spec.litellm_key:
            # Model traffic routes through the proxy under a per-run virtual
            # key, which is what makes attribution accurate rather than
            # estimated (SPEC 5.5).
            env["OPENAI_API_KEY"] = spec.litellm_key
            env["LITELLM_KEY"] = spec.litellm_key
        return env

    def _submit_sync(self, spec: JobSpec) -> RunHandle:
        job_dir = self.job_dir(spec.job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / _CONFIG_FILE).write_text(
            yaml.safe_dump(self._render_config(spec), sort_keys=True)
        )
        (job_dir / _EXIT_CODE_FILE).unlink(missing_ok=True)

        # `--yes` because there is nobody at this terminal. A task declaring
        # `[verifier.env]` -- which is every apex task, since that is how the
        # judge credentials reach the grader -- makes `harbor run` print the
        # variable list and ask "Proceed? (Y/n)". We start the child with stdin
        # on /dev/null, so the read returns EOF, harbor aborts, and the job
        # fails with `harbor exited 1` and a log nobody would connect to a
        # prompt (found running ticket 015's first gate rung).
        #
        # Auto-confirming is not skipping the check. The prompt asks whether
        # this run may read the host environment, and that consent was given at
        # submit time by the operator who queued the job into a worker they
        # configured with those credentials. Harbor still *errors* on variables
        # a task requires and the environment does not have (`missing`, above
        # the confirm branch in its own CLI), and `--yes` does not touch that.
        command = (
            f"{_shell_quote(self._harbor_bin)} run "
            f"-c {_shell_quote(_CONFIG_FILE)} "
            f"--env {_shell_quote(spec.environment or self._environment)} "
            f"--yes "
            f">> {_shell_quote(_LOG_FILE)} 2>&1; "
            f"echo $? > {_shell_quote(_EXIT_CODE_FILE)}"
        )
        process = subprocess.Popen(  # noqa: S602 -- command is built from quoted parts
            ["/bin/sh", "-c", command],
            cwd=job_dir,
            env=self._child_env(spec, job_dir),
            # Own session: the job outlives the API process that started it.
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        handle = RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref=str(process.pid),
            output_dir=self._harbor_output_dir(spec.job_id),
            started_at=datetime.now(UTC),
        )
        self._write_handle(handle)
        return handle

    async def submit(self, spec: JobSpec) -> RunHandle:
        return await asyncio.to_thread(self._submit_sync, spec)

    # -- status ----------------------------------------------------------

    def _handle_path(self, job_id: UUID) -> Path:
        return self.job_dir(job_id) / _HANDLE_FILE

    def _write_handle(self, handle: RunHandle) -> None:
        self._handle_path(handle.job_id).write_text(handle.model_dump_json(indent=2))

    def read_handle(self, job_id: UUID) -> RunHandle | None:
        """Rehydrate a handle from disk. This is the resume path."""
        path = self._handle_path(job_id)
        if not path.exists():
            return None
        return RunHandle.model_validate_json(path.read_text())

    def _status_sync(self, handle: RunHandle) -> RunHandle:
        persisted = self.read_handle(handle.job_id) or handle
        if persisted.status in (
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        ):
            return persisted

        exit_code_path = self.job_dir(handle.job_id) / _EXIT_CODE_FILE
        if exit_code_path.exists():
            code = _read_exit_code(exit_code_path)
            persisted.status = RunStatus.SUCCEEDED if code == 0 else RunStatus.FAILED
            persisted.finished_at = datetime.now(UTC)
            if code != 0:
                persisted.error = f"harbor exited {code}; see {_LOG_FILE}"
            self._write_handle(persisted)
            return persisted

        if persisted.external_ref and _pid_alive(int(persisted.external_ref)):
            persisted.status = RunStatus.RUNNING
            return persisted

        # No exit code and no process: the child was killed before its wrapper
        # could record anything. Report it rather than leaving the job RUNNING
        # forever -- a stuck job nobody can see is worse than a failed one.
        persisted.status = RunStatus.FAILED
        persisted.finished_at = datetime.now(UTC)
        persisted.error = "harbor process disappeared without an exit code"
        self._write_handle(persisted)
        return persisted

    async def status(self, handle: RunHandle) -> RunHandle:
        return await asyncio.to_thread(self._status_sync, handle)

    # -- cancel ----------------------------------------------------------

    def _cancel_sync(self, handle: RunHandle) -> RunHandle:
        persisted = self.read_handle(handle.job_id) or handle
        if persisted.external_ref:
            # Kill the process group: `harbor run` spawns containers and child
            # processes, and signalling only the shell orphans them. An already
            # dead process is not an error -- cancelling a finished job should
            # be idempotent.
            with contextlib.suppress(ProcessLookupError, PermissionError, ValueError):
                os.killpg(os.getpgid(int(persisted.external_ref)), signal.SIGTERM)
        persisted.status = RunStatus.CANCELLED
        persisted.finished_at = datetime.now(UTC)
        self._write_handle(persisted)
        return persisted

    async def cancel(self, handle: RunHandle) -> RunHandle:
        return await asyncio.to_thread(self._cancel_sync, handle)

    # -- collect ---------------------------------------------------------

    def _collect_sync(self, handle: RunHandle) -> dict[str, Any]:
        output_dir = handle.output_dir or self._harbor_output_dir(handle.job_id)
        result_path = Path(output_dir) / "result.json"
        if not result_path.exists():
            raise FileNotFoundError(
                f"no Harbor result at {result_path}; job may still be running"
            )
        return json.loads(result_path.read_text())

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Harbor's `JobResult`, as a dict, verbatim (SPEC 7.1 category A)."""
        return await asyncio.to_thread(self._collect_sync, handle)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _read_exit_code(path: Path) -> int:
    text = path.read_text().strip()
    try:
        return int(text)
    except ValueError:
        return 1


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"
