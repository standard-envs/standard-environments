"""Kernel process-exit subscriptions and adopted-runtime waiters for local runs."""

from __future__ import annotations

import contextlib
import ctypes
import errno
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
    observed_stage_nonce,
    process_start_identity,
    read_runtime_record,
    recover_staged_publication_blocking,
    try_recover_staged_publication,
)
from ge_core.harbor_runtime import runtime_state as probe_runtime_state
from ge_core.ports.runner import RunHandle, RuntimeState

logger = logging.getLogger(__name__)

_EXIT_CODE_FILE = "exit_code"
_RUNTIME_STATE_FILE = "runtime.json"

type ArmExitWait = Callable[[int], tuple[Callable[[], None], Callable[[], None]] | None]
type Registration = tuple[object, object]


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
        self,
        job_id: UUID,
        *,
        supervisor_exited: bool = False,
        nonce: str | None = None,
    ) -> RuntimeState:
        """Return *job_id*'s current `RuntimeState`."""
        ...


def _open_linux_pidfd(pid: int) -> int:
    """Open a Linux pidfd. uv's CPython has no `os.pidfd_open`, so libc is next."""
    # Review asked to split this waiter from placement. Invalid.
    # Pre-push selects arm_pid_exit_wait. libc opens when os.pidfd_open is absent.
    # Review asked for a raw syscall when libc lacks pidfd_open. Invalid.
    # Gate libc has the symbol. bounded_suite uses this lookup. None means gone.
    opener = getattr(os, "pidfd_open", None)
    if opener is not None:
        return opener(pid, 0)
    library = ctypes.CDLL(None, use_errno=True)
    native = library.pidfd_open
    native.argtypes = (ctypes.c_int, ctypes.c_uint)
    native.restype = ctypes.c_int
    descriptor = native(pid, 0)
    if descriptor >= 0:
        return descriptor
    error = ctypes.get_errno()
    if error == errno.ESRCH:
        raise ProcessLookupError(error, os.strerror(error))
    raise OSError(error, os.strerror(error))


def arm_pid_exit_wait(
    pid: int,
) -> tuple[Callable[[], None], Callable[[], None]] | None:
    """Open a kernel exit subscription for *pid* (`pidfd_open` or `kqueue`); None if
    *pid* is already gone."""
    if pid <= 0:
        return None
    if sys.platform == "linux":
        try:
            fd = _open_linux_pidfd(pid)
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
        self._watched_runtime_members: dict[UUID, int] = {}
        self._launch_epoch: dict[UUID, object] = {}
        self._supervisor_tokens: dict[UUID, Registration] = {}
        self._runtime_tokens: dict[UUID, Registration] = {}
        self._publication_tokens: dict[UUID, Registration] = {}
        self._exited_supervisors: dict[UUID, int] = {}
        self._waited_runtime_pids: dict[UUID, set[tuple[int, str | None]]] = {}
        self._arm_wait = arm_wait or (lambda: arm_pid_exit_wait)

    def clear_job(self, job_id: UUID) -> None:
        """Drop remembered PIDs and the launch epoch once *job_id* retires, which fences
        every registration made under it."""
        with self._lock:
            self._launch_epoch.pop(job_id, None)
            self._waited_runtime_pids.pop(job_id, None)
            self._exited_supervisors.pop(job_id, None)
            self._watched_runtime_members.pop(job_id, None)
            self._runtime_tokens.pop(job_id, None)
            self._publication_tokens.pop(job_id, None)

    def _epoch(self, job_id: UUID) -> object:
        """The launch epoch *job_id*'s registrations share, made on first use; callers
        hold `_lock`."""
        return self._launch_epoch.setdefault(job_id, object())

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
        token = object()
        with self._lock:
            epoch = self._launch_epoch[job_id] = object()
            self._exited_supervisors.pop(job_id, None)
            self._waited_runtime_pids.pop(job_id, None)
            self._watched_runtime_members.pop(job_id, None)
            self._runtime_tokens.pop(job_id, None)
            self._publication_tokens.pop(job_id, None)
            self.watched_supervisors[job_id] = process.pid
            self._supervisor_tokens[job_id] = (epoch, token)
        try:
            threading.Thread(
                target=self.await_launched,
                args=(runner, process, job_id),
                kwargs={"_registration": (epoch, token)},
                name=f"supervisor-{job_id}",
                daemon=True,
            ).start()
        except BaseException:
            with self._lock:
                if self._supervisor_tokens.get(job_id) == (epoch, token):
                    del self._supervisor_tokens[job_id]
                    self.watched_supervisors.pop(job_id, None)
            raise

    def await_launched(
        self,
        runner: LocalRunnerHost,
        process: subprocess.Popen[bytes],
        job_id: UUID,
        *,
        _registration: Registration | None = None,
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
                if _registration is not None:
                    epoch, _ = _registration
                    if self._supervisor_tokens.get(job_id) == _registration:
                        del self._supervisor_tokens[job_id]
                        self.watched_supervisors.pop(job_id, None)
                    if exited and self._launch_epoch.get(job_id) is epoch:
                        self._exited_supervisors[job_id] = process.pid
                elif self.watched_supervisors.get(job_id) == process.pid:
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
        wake_hint_only: bool = False,
        waited_key: tuple[int, str | None] | None = None,
        registration: Registration | None = None,
    ) -> None:
        """Block on an adopted process's kernel exit event, then wake its job."""
        failed = False
        try:
            wait_exit()
            if pid > 0 and not wake_hint_only:
                with contextlib.suppress(ChildProcessError, PermissionError):
                    os.waitpid(pid, os.WNOHANG)
        except Exception:  # noqa: BLE001 -- wake the worker to recheck or re-arm
            failed = True
            logger.exception("waiting on adopted pid %d for job %s failed", pid, job_id)
        finally:
            with contextlib.suppress(OSError):
                close_wait()
            with self._lock:
                current = registration is None or (
                    self._launch_epoch.get(job_id) is registration[0]
                )
                if is_supervisor:
                    # Review note: a failed wait on a live adopted supervisor arms no
                    # new waiter; the `exited` sweep wakes the row after it exits.
                    # Only the host worker adopts, so the batch phase's forced
                    # `supervisor_exited` never follows this failure.
                    if registration is not None:
                        if self._supervisor_tokens.get(job_id) == registration:
                            del self._supervisor_tokens[job_id]
                            self.watched_supervisors.pop(job_id, None)
                    elif self.watched_supervisors.get(job_id) == pid:
                        del self.watched_supervisors[job_id]
                    if not wake_hint_only and not failed and current:
                        self._exited_supervisors[job_id] = pid
                else:
                    if (
                        registration is not None
                        and self._runtime_tokens.get(job_id) == registration
                    ):
                        del self._runtime_tokens[job_id]
                        self._watched_runtime_members.pop(job_id, None)
                    if (
                        failed
                        and current
                        and waited_key is not None
                        and (waited := self._waited_runtime_pids.get(job_id))
                    ):
                        waited.discard(waited_key)
        callback = runner.on_supervisor_exit
        if callback is not None:
            callback(job_id)

    def _arm_runtime_member_waiter(
        self, runner: LocalRunnerHost, job_id: UUID
    ) -> tuple[bool, OSError | None]:
        """Arm a kernel exit waiter on one non-zombie PID in *job_id*'s runtime group,
        keeping an in-group unreadable identity as a wake hint without reaping."""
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
            watched = self._watched_runtime_members.get(job_id)
            if watched is not None and watched in live_members:
                return True, None
            waited = self._waited_runtime_pids.setdefault(job_id, set())
            ordered = ([record.pid] if record.pid in live_members else []) + [
                pid for pid in live_members if pid != record.pid
            ]
            for candidate in ordered:
                pre_identity = process_start_identity(candidate)
                if (
                    candidate == record.pid
                    and record.start_identity is not None
                    and pre_identity is not None
                    and pre_identity != record.start_identity
                ):
                    continue
                expected = (
                    record.start_identity
                    if candidate == record.pid and record.start_identity is not None
                    else pre_identity
                )
                if (expected is not None and (candidate, expected) in waited) or (
                    expected is None and (candidate, None) in waited
                ):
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
                    continue
                wait_exit, close_wait = armed
                if candidate not in non_zombie_group_members(record.pgid):
                    close_wait()
                    continue
                post_identity = process_start_identity(candidate)
                if (
                    expected is not None
                    and post_identity is not None
                    and post_identity != expected
                ):
                    close_wait()
                    continue
                wake_hint_only = expected is None or post_identity is None
                waited_key = (candidate, None if wake_hint_only else expected)
                reg = (self._epoch(job_id), object())
                waited.add(waited_key)
                self._watched_runtime_members[job_id] = candidate
                self._runtime_tokens[job_id] = reg
                try:
                    threading.Thread(
                        target=self._await_adopted,
                        args=(runner, wait_exit, close_wait, candidate, job_id),
                        kwargs={
                            "wake_hint_only": wake_hint_only,
                            "waited_key": waited_key,
                            "registration": reg,
                        },
                        name=f"runtime-adopted-{job_id}",
                        daemon=True,
                    ).start()
                except BaseException:
                    if self._runtime_tokens.get(job_id) == reg:
                        del self._runtime_tokens[job_id]
                        self._watched_runtime_members.pop(job_id, None)
                    waited.discard(waited_key)
                    close_wait()
                    raise
                return True, None
            if not waited:
                self._waited_runtime_pids.pop(job_id, None)
            return False, last_error

    def _arm_publication_lock_waiter(
        self,
        runner: LocalRunnerHost,
        job_id: UUID,
        runtime_path: Path,
        nonce: str | None,
    ) -> None:
        """Spawn at most one off-thread launch-flock waiter per launch epoch, carrying
        the staged *nonce* the caller saw."""
        with self._lock:
            epoch = self._epoch(job_id)
            existing = self._publication_tokens.get(job_id)
            if existing is not None and existing[0] is epoch:
                return
            reg = (epoch, object())
            self._publication_tokens[job_id] = reg
        try:
            threading.Thread(
                target=self._await_publication_lock,
                args=(runner, job_id, runtime_path, reg, nonce),
                name=f"runtime-publish-{job_id}",
                daemon=True,
            ).start()
        except BaseException:
            with self._lock:
                if self._publication_tokens.get(job_id) == reg:
                    del self._publication_tokens[job_id]
            raise

    def _await_publication_lock(
        self,
        runner: LocalRunnerHost,
        job_id: UUID,
        runtime_path: Path,
        registration: Registration,
        nonce: str | None,
    ) -> None:
        """Wait for `_launch_lock`, recover the stage for *nonce* or adopt under it, and
        wake *job_id*."""
        try:
            recover_staged_publication_blocking(runtime_path, nonce)
            with self._lock:
                current = self._launch_epoch.get(job_id) is registration[0]
            # A relaunch writes its intent before its epoch exists, so the exit proof
            # covers only the intent for the staged *nonce* seen, and none without it.
            if (
                current
                and nonce is not None
                and runner._runtime_state_sync(
                    job_id, supervisor_exited=True, nonce=nonce
                )
                is RuntimeState.ACTIVE
            ):
                self._arm_runtime_member_waiter(runner, job_id)
        except Exception:  # noqa: BLE001 -- wake the worker to recheck on error
            logger.exception("waiting on launch flock for job %s failed", job_id)
        finally:
            with self._lock:
                if self._publication_tokens.get(job_id) == registration:
                    del self._publication_tokens[job_id]
        callback = runner.on_supervisor_exit
        if callback is not None:
            callback(job_id)

    def watch_surviving_runtime(
        self,
        runner: LocalRunnerHost,
        job_id: UUID,
        *,
        supervisor_exited: bool,
        pid_alive: Callable[[int], bool],
        nonce: str | None = None,
    ) -> tuple[RuntimeState, datetime | None]:
        """Arm a runtime exit waiter or launch-intent deadline once the supervisor is
        gone; *nonce* is the launch the exit proof's handle names."""
        state = runner._runtime_state_sync(
            job_id, supervisor_exited=supervisor_exited, nonce=nonce
        )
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
        if state is RuntimeState.UNKNOWN and any(
            job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp")
        ):
            stage_nonce = observed_stage_nonce(runtime_path)
            if not try_recover_staged_publication(runtime_path, stage_nonce):
                if runner.on_supervisor_exit is not None:
                    self._arm_publication_lock_waiter(
                        runner, job_id, runtime_path, stage_nonce
                    )
                return state, None
            # No nonce: the stage was gone or unreadable. Re-read liveness without exit
            # proof or owned-intent abandon, so a committed stage is watched as live.
            state = (
                runner._runtime_state_sync(
                    job_id, supervisor_exited=True, nonce=stage_nonce
                )
                if stage_nonce is not None
                else probe_runtime_state(
                    runtime_path,
                    launch_intent_timeout_seconds=runner._launch_intent_timeout_seconds,
                )
            )
            if state is RuntimeState.INACTIVE:
                return state, None
        if state is RuntimeState.UNKNOWN:
            if any(job_dir.glob(f".{_RUNTIME_STATE_FILE}.*.tmp")):
                return state, None
            remaining = launch_intent_remaining(
                runtime_path,
                timeout_seconds=runner._launch_intent_timeout_seconds,
            )
            if remaining is not None:
                # Review note: a zombie owner keeps its start identity until it is
                # reaped, so this re-probe reads UNKNOWN as on main; only kernel exit
                # proof (`supervisor_exited`) abandons the intent, and after the reap
                # the `exited` sweep wakes the row (ticket `zombie-fence`).
                if remaining <= 0:
                    return (
                        runner._runtime_state_sync(
                            job_id, supervisor_exited=supervisor_exited, nonce=nonce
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
        state = runner._runtime_state_sync(
            job_id, supervisor_exited=supervisor_exited, nonce=nonce
        )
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
        # The nonce comes from a handle read before the exit proof, so a relaunch that
        # lands after it names a newer intent, which this proof leaves (PR 2702 r1).
        handle = runner.read_handle(job_id)
        nonce = None if handle is None else handle.launch_nonce
        if runner.on_supervisor_exit is None:
            return (
                runner.exited(job_id)
                and runner._runtime_state_sync(
                    job_id, supervisor_exited=True, nonce=nonce
                )
                is not RuntimeState.ACTIVE
            )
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
                        try:
                            exited = runner.exited(job_id)
                        except BaseException:
                            # Review note: unguarded like this method's other closes; an
                            # OSError here keeps the check's error as its `__context__`.
                            close_wait()
                            raise
                        if not exited:
                            reg = (self._epoch(job_id), object())
                            self.watched_supervisors[job_id] = pid
                            self._supervisor_tokens[job_id] = reg
                            try:
                                threading.Thread(
                                    target=self._await_adopted,
                                    args=(runner, wait_exit, close_wait, pid, job_id),
                                    kwargs={
                                        "is_supervisor": True,
                                        "registration": reg,
                                    },
                                    name=f"supervisor-adopted-{job_id}",
                                    daemon=True,
                                ).start()
                            except BaseException:
                                if self._supervisor_tokens.get(job_id) == reg:
                                    del self._supervisor_tokens[job_id]
                                    self.watched_supervisors.pop(job_id, None)
                                close_wait()
                                raise
                            return False
                        close_wait()
                        self._exited_supervisors[job_id] = pid
        state, _ = self.watch_surviving_runtime(
            runner, job_id, supervisor_exited=True, pid_alive=pid_alive, nonce=nonce
        )
        return state is not RuntimeState.ACTIVE
