"""Kernel process-exit subscriptions and adopted-runtime waiters for local runs."""

from __future__ import annotations

import contextlib
import logging
import os
import select
import selectors
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from uuid import UUID

from ge_core.harbor_runtime import (
    group_visibility_restricted,
    launch_intent_remaining,
    non_zombie_group_members,
    process_start_identity,
    read_runtime_record,
)
from ge_core.ports.runner import RunHandle, RuntimeState

logger = logging.getLogger(__name__)

_EXIT_CODE_FILE = "exit_code"
_RUNTIME_STATE_FILE = "runtime.json"

type ArmExitWait = Callable[[int], tuple[Callable[[], None], Callable[[], None]] | None]


class LocalRunnerHost(Protocol):
    """Runner boundary used by `LocalSupervisorWaiters` to inspect a local job."""

    on_supervisor_exit: Callable[[UUID], None] | None
    _launch_intent_timeout_seconds: float

    def job_dir(self, job_id: UUID) -> Path:
        """Directory holding the job's handle, exit receipt, and runtime record."""
        ...

    def read_handle(self, job_id: UUID) -> RunHandle | None:
        """Rehydrate the persisted `RunHandle` for *job_id*, or None if absent."""
        ...

    def exited(self, job_id: UUID) -> bool:
        """True if *job_id*'s supervisor published an exit code or is no longer live."""
        ...

    def _runtime_state_sync(
        self, job_id: UUID, *, supervisor_exited: bool = False
    ) -> RuntimeState:
        """Return *job_id*'s current `RuntimeState`."""
        ...


def arm_pid_exit_wait(
    pid: int,
) -> tuple[Callable[[], None], Callable[[], None]] | None:
    """Open a kernel exit subscription for *pid* (`pidfd_open` or `kqueue`); None if
    *pid* is already gone."""
    if pid <= 0:
        return None
    if sys.platform == "linux":
        try:
            fd = os.pidfd_open(pid, 0)
        except ProcessLookupError:
            return None
        selector: selectors.BaseSelector | None = None
        try:
            selector = selectors.DefaultSelector()
            selector.register(fd, selectors.EVENT_READ)
        except BaseException:
            if selector is not None:
                selector.close()
            os.close(fd)
            raise

        def wait_linux() -> None:
            """Block until the kernel marks *pid*'s pidfd readable on exit."""
            assert selector is not None
            selector.select(None)

        def close_linux() -> None:
            """Release the selector and pidfd."""
            assert selector is not None
            selector.close()
            os.close(fd)

        return wait_linux, close_linux
    if sys.platform == "darwin":
        kq = select.kqueue()
        try:
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            kq.control([event], 0, 0)
        except ProcessLookupError:
            kq.close()
            return None
        except BaseException:
            kq.close()
            raise

        def wait_darwin() -> None:
            """Block until `kqueue` delivers `KQ_NOTE_EXIT` for *pid*."""
            kq.control(None, 1, None)

        return wait_darwin, kq.close
    raise RuntimeError(f"process exit events unsupported on {sys.platform}")


class LocalSupervisorWaiters:
    """Track one OS exit waiter per local job across launched and adopted processes."""

    def __init__(self, *, arm_wait: Callable[[], ArmExitWait] | None = None) -> None:
        """Initialize per-host OS waiter bookkeeping for kernel handles."""
        self._lock = threading.RLock()
        # Review: OS process handles live in this host's kernel process table, not in
        # Postgres; this tracks active waiter threads and kernel-confirmed supervisor
        # exits to stop duplicate handles or zombie-PID strandings (Code rule 13).
        self.watched_supervisors: dict[UUID, int] = {}
        self._exited_supervisors: dict[UUID, int] = {}
        self._waited_runtime_pids: dict[UUID, set[int]] = {}
        self._arm_wait = arm_wait or (lambda: arm_pid_exit_wait)

    def clear_job(self, job_id: UUID) -> None:
        """Drop remembered PIDs once *job_id*'s runtime record is retired."""
        with self._lock:
            self._waited_runtime_pids.pop(job_id, None)
            self._exited_supervisors.pop(job_id, None)

    def supervisor_exited(self, job_id: UUID, external_ref: str | None) -> bool:
        """True if kernel exit was already observed for *job_id*'s supervisor PID."""
        if not external_ref:
            return False
        try:
            pid = int(external_ref)
        except ValueError:
            return False
        with self._lock:
            return self._exited_supervisors.get(job_id) == pid

    def watch_launched_supervisor(
        self,
        runner: LocalRunnerHost,
        process: subprocess.Popen[bytes],
        job_id: UUID,
    ) -> None:
        """Start the daemon thread that reaps a newly spawned supervisor on exit."""
        with self._lock:
            self._exited_supervisors.pop(job_id, None)
            self.watched_supervisors[job_id] = process.pid
        try:
            threading.Thread(
                target=self.await_launched,
                args=(runner, process, job_id),
                name=f"supervisor-{job_id}",
                daemon=True,
            ).start()
        except BaseException:
            with self._lock:
                if self.watched_supervisors.get(job_id) == process.pid:
                    del self.watched_supervisors[job_id]
            raise

    def await_launched(
        self,
        runner: LocalRunnerHost,
        process: subprocess.Popen[bytes],
        job_id: UUID,
    ) -> None:
        """Reap the launched supervisor on exit, then invoke `on_supervisor_exit`."""
        exited = False
        try:
            process.wait()
            exited = True
        except Exception:  # noqa: BLE001 -- wake the worker to recheck on error
            logger.exception(
                "waiting on supervisor %d for job %s failed", process.pid, job_id
            )
        finally:
            with self._lock:
                if self.watched_supervisors.get(job_id) == process.pid:
                    del self.watched_supervisors[job_id]
                    if exited:
                        self._exited_supervisors[job_id] = process.pid
        callback = runner.on_supervisor_exit
        if callback is not None:
            callback(job_id)

    def _await_adopted(
        self,
        runner: LocalRunnerHost,
        wait_exit: Callable[[], None],
        close_wait: Callable[[], None],
        pid: int,
        job_id: UUID,
        *,
        is_supervisor: bool = False,
    ) -> None:
        """Block on an adopted process's kernel exit event, then wake its job."""
        failed = False
        try:
            wait_exit()
            if pid > 0:
                with contextlib.suppress(ChildProcessError, PermissionError):
                    os.waitpid(pid, os.WNOHANG)
        except Exception:  # noqa: BLE001 -- wake the worker to recheck or re-arm
            failed = True
            logger.exception("waiting on adopted pid %d for job %s failed", pid, job_id)
        finally:
            with contextlib.suppress(OSError):
                close_wait()
            with self._lock:
                if self.watched_supervisors.get(job_id) == pid:
                    del self.watched_supervisors[job_id]
                    if is_supervisor and not failed:
                        self._exited_supervisors[job_id] = pid
                if failed and (waited := self._waited_runtime_pids.get(job_id)):
                    waited.discard(pid)
        callback = runner.on_supervisor_exit
        if callback is not None:
            callback(job_id)

    def _arm_runtime_member_waiter(
        self, runner: LocalRunnerHost, job_id: UUID
    ) -> tuple[bool, OSError | None]:
        """Arm a kernel exit waiter on one non-zombie PID in *job_id*'s runtime group,
        returning `(armed, last_oserror)` without re-arming a PID already waited."""
        try:
            record = read_runtime_record(runner.job_dir(job_id) / _RUNTIME_STATE_FILE)
        except FileNotFoundError:
            return False, None
        except OSError as exc:
            return False, exc
        except (UnicodeError, ValueError):
            return False, None
        arm = self._arm_wait()
        last_error: OSError | None = None
        with self._lock:
            live_members = non_zombie_group_members(record.pgid)
            watched = self.watched_supervisors.get(job_id)
            if watched is not None and watched in live_members:
                return True, None
            waited = self._waited_runtime_pids.setdefault(job_id, set())
            ordered = ([record.pid] if record.pid in live_members else []) + [
                pid for pid in live_members if pid != record.pid
            ]
            for candidate in (pid for pid in ordered if pid not in waited):
                expected = (
                    record.start_identity
                    if candidate == record.pid
                    else process_start_identity(candidate)
                )
                if expected is None:
                    waited.add(candidate)
                    continue
                try:
                    armed = arm(candidate)
                except OSError as exc:
                    last_error = exc
                    logger.warning(
                        "arming runtime exit waiter for job %s pid %d failed",
                        job_id,
                        candidate,
                        exc_info=True,
                    )
                    continue
                if armed is None:
                    waited.add(candidate)
                    continue
                wait_exit, close_wait = armed
                if process_start_identity(
                    candidate
                ) != expected or candidate not in non_zombie_group_members(record.pgid):
                    close_wait()
                    waited.add(candidate)
                    continue
                waited.add(candidate)
                self.watched_supervisors[job_id] = candidate
                try:
                    threading.Thread(
                        target=self._await_adopted,
                        args=(runner, wait_exit, close_wait, candidate, job_id),
                        name=f"runtime-adopted-{job_id}",
                        daemon=True,
                    ).start()
                except BaseException:
                    if self.watched_supervisors.get(job_id) == candidate:
                        del self.watched_supervisors[job_id]
                    waited.discard(candidate)
                    close_wait()
                    raise
                return True, None
            if not waited:
                self._waited_runtime_pids.pop(job_id, None)
            return False, last_error

    def watch_surviving_runtime(
        self,
        runner: LocalRunnerHost,
        job_id: UUID,
        *,
        supervisor_exited: bool,
        pid_alive: Callable[[int], bool],
    ) -> tuple[RuntimeState, datetime | None]:
        """Arm a runtime exit waiter or launch-intent deadline once the supervisor is
        gone; idempotent and safe to call twice for the same job."""
        state = runner._runtime_state_sync(job_id, supervisor_exited=supervisor_exited)
        if state is RuntimeState.INACTIVE:
            return state, None
        supervisor_alive = False
        if not supervisor_exited:
            handle = runner.read_handle(job_id)
            if handle is not None and handle.external_ref:
                with contextlib.suppress(ValueError):
                    supervisor_alive = pid_alive(int(handle.external_ref))
        if supervisor_alive:
            return state, None
        job_dir = runner.job_dir(job_id)
        runtime_path = job_dir / _RUNTIME_STATE_FILE
        if state is RuntimeState.UNKNOWN:
            if any(job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp")):
                return state, None
            remaining = launch_intent_remaining(
                runtime_path,
                timeout_seconds=runner._launch_intent_timeout_seconds,
            )
            if remaining is not None:
                if remaining <= 0:
                    return (
                        runner._runtime_state_sync(
                            job_id, supervisor_exited=supervisor_exited
                        ),
                        None,
                    )
                return state, datetime.now(UTC) + timedelta(seconds=remaining)
            try:
                record = read_runtime_record(runtime_path)
            except (OSError, UnicodeError, ValueError):
                return state, None
            if not group_visibility_restricted(record.pgid):
                return state, None
        if runner.on_supervisor_exit is None:
            return state, None
        armed, arm_error = self._arm_runtime_member_waiter(runner, job_id)
        if armed:
            return state, None
        state = runner._runtime_state_sync(job_id, supervisor_exited=supervisor_exited)
        if state is not RuntimeState.INACTIVE:
            if arm_error is not None:
                raise arm_error
            try:
                checked = read_runtime_record(runtime_path)
            except (OSError, UnicodeError, ValueError):
                checked = None
            if checked is not None and group_visibility_restricted(checked.pgid):
                raise PermissionError(
                    f"process group {checked.pgid} visibility is restricted"
                )
        return state, None

    def adopt_or_exited(
        self,
        runner: LocalRunnerHost,
        job_id: UUID,
        *,
        pid_alive: Callable[[int], bool],
    ) -> bool:
        """True if *job_id*'s supervisor and runtime ended; else arm a kernel exit
        waiter (`pidfd_open` or `kqueue`) before the dead-pid check."""
        if (runner.job_dir(job_id) / _EXIT_CODE_FILE).exists():
            return True
        if runner.on_supervisor_exit is None:
            return (
                runner.exited(job_id)
                and runner._runtime_state_sync(job_id, supervisor_exited=True)
                is not RuntimeState.ACTIVE
            )
        handle = runner.read_handle(job_id)
        if handle is None or not handle.external_ref:
            runtime_path = runner.job_dir(job_id) / _RUNTIME_STATE_FILE
            if not runtime_path.exists() and not runtime_path.is_symlink():
                return False
            state, _ = self.watch_surviving_runtime(
                runner, job_id, supervisor_exited=True, pid_alive=pid_alive
            )
            return state is not RuntimeState.ACTIVE
        try:
            pid = int(handle.external_ref)
        except ValueError:
            return False
        arm = self._arm_wait()
        with self._lock:
            if self._exited_supervisors.get(job_id) != pid:
                watched = self.watched_supervisors.get(job_id)
                if watched == pid and not runner.exited(job_id):
                    return False
                if watched is None:
                    armed = arm(pid)
                    if armed is None:
                        self._exited_supervisors[job_id] = pid
                    else:
                        wait_exit, close_wait = armed
                        if not runner.exited(job_id):
                            self.watched_supervisors[job_id] = pid
                            try:
                                threading.Thread(
                                    target=self._await_adopted,
                                    args=(runner, wait_exit, close_wait, pid, job_id),
                                    kwargs={"is_supervisor": True},
                                    name=f"supervisor-adopted-{job_id}",
                                    daemon=True,
                                ).start()
                            except BaseException:
                                if self.watched_supervisors.get(job_id) == pid:
                                    del self.watched_supervisors[job_id]
                                close_wait()
                                raise
                            return False
                        close_wait()
                        self._exited_supervisors[job_id] = pid
        state, _ = self.watch_surviving_runtime(
            runner, job_id, supervisor_exited=True, pid_alive=pid_alive
        )
        return state is not RuntimeState.ACTIVE
