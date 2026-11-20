"""Durable identity and liveness for the local Harbor process group.

The launch supervisor and Harbor deliberately live in separate sessions.  A
SIGKILLed supervisor therefore cannot be the only process identity we persist:
Harbor may still be spending after the supervisor pid is gone.  The tiny
``main`` below runs as Harbor's session leader, publishes its kernel start
identity before ``exec``, and keeps the same pid/pgid across that exec.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid4

from ge_core.ports.runner import RunHandle, RuntimeState

_SYSTEM_POPEN = subprocess.Popen
LAUNCH_INTENT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class RuntimeRecord:
    run_id: str
    pid: int
    pgid: int
    start_identity: str


@dataclass(frozen=True, slots=True)
class LaunchIntent:
    """A nonce-fenced handoff between launcher, supervisor, and runtime."""

    run_id: str
    owner_pid: int
    owner_start_identity: str
    created_at: float


def process_start_identity(pid: int) -> str | None:
    """Return a kernel-backed identity that changes when a pid is reused."""
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text()
            # comm is parenthesised and may contain spaces or right parens. The
            # final right paren is the only safe boundary before field 3.
            fields_after_comm = stat_text[stat_text.rfind(")") + 2 :].split()
            start_ticks = fields_after_comm[19]  # proc_pid_stat(5), field 22
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except (OSError, UnicodeError, IndexError, ValueError):
            return None
        if not start_ticks or not boot_id:
            return None
        return f"linux:{boot_id}:{start_ticks}"

    if sys.platform == "darwin":
        ps = Path("/bin/ps")
        if not ps.exists():
            ps = Path("/usr/bin/ps")
        try:
            process = _SYSTEM_POPEN(
                [str(ps), "-o", "lstart=", "-p", str(pid)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            )
            stdout, _ = process.communicate(timeout=5)
        except (OSError, UnicodeError, ValueError):
            return None
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            return None
        started = stdout.strip()
        if process.returncode != 0 or not started or "\n" in started:
            return None
        return f"darwin:{started}"

    return None


def _proc_hides_pids() -> bool:
    """True when Linux `/proc` is unreadable or mounted with `hidepid` enabled."""
    try:
        mounts = Path("/proc/mounts").read_text()
    except OSError:
        return True
    for line in mounts.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1] == "/proc" and parts[2] == "proc":
            for opt in parts[3].split(","):
                if opt.startswith("hidepid=") and opt.split("=", 1)[1] not in {
                    "0",
                    "off",
                }:
                    return True
            return False
    return False


def _group_member_states(
    pgid: int, *, strict: bool = False
) -> list[tuple[int, int, bool]] | None:
    """Return `(pid, uid, is_zombie)` for each process in *pgid*, or None if unread."""
    if pgid <= 0:
        return []
    if sys.platform.startswith("linux"):
        if strict and _proc_hides_pids():
            return None
        members: list[tuple[int, int, bool]] = []
        try:
            entries = list(Path("/proc").iterdir())
        except OSError:
            return None
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                uid = entry.stat().st_uid
                stat_text = (entry / "stat").read_text()
                fields = stat_text[stat_text.rfind(")") + 2 :].split()
                if int(fields[2]) == pgid:
                    members.append((int(entry.name), uid, fields[0] in {"Z", "X", "x"}))
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, UnicodeError, IndexError, ValueError):
                if strict:
                    return None
                continue
        return members
    if sys.platform == "darwin":
        ps = Path("/bin/ps")
        if not ps.exists():
            ps = Path("/usr/bin/ps")
        try:
            process = _SYSTEM_POPEN(
                [str(ps), "-axo", "pid=,pgid=,uid=,state="],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            )
            stdout, _ = process.communicate(timeout=5)
        except (OSError, UnicodeError, ValueError):
            return None
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            return None
        if process.returncode != 0:
            return None
        members = []
        for line in stdout.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            try:
                pid, group, uid = int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if group == pgid:
                members.append((pid, uid, parts[3].upper().startswith("Z")))
        return members
    return None


def non_zombie_group_members(pgid: int) -> list[int]:
    """Return live non-zombie PIDs owned by this user in process group *pgid*."""
    states = _group_member_states(pgid, strict=False)
    if not states:
        return []
    my_uid = os.getuid()
    return [pid for pid, uid, is_zombie in states if uid == my_uid and not is_zombie]


def group_visibility_restricted(pgid: int) -> bool:
    """True when process-group membership for *pgid* cannot be read completely."""
    return pgid > 0 and _group_member_states(pgid, strict=True) is None


def pid_is_zombie(pid: int) -> bool:
    """True when Linux `/proc/<pid>/stat` proves *pid* is in zombie or dead state."""
    if pid <= 0 or not sys.platform.startswith("linux"):
        return False
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text()
        fields = stat_text[stat_text.rfind(")") + 2 :].split()
    except (OSError, UnicodeError, IndexError, ValueError):
        return False
    return bool(fields) and fields[0] in {"Z", "X", "x"}


def _sync_directory(directory: Path) -> None:
    """Fsync *directory* so a rename or unlink inside it survives a crash."""
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    directory_fd = os.open(directory, directory_flags)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _write_payload(path: Path, payload: dict[str, object], run_id: str) -> None:
    """Atomically publish one owner-only, fsynced runtime state payload."""
    staged = path.with_name(f".{path.name}.{run_id}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(staged, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            json.dump(payload, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        _sync_directory(path.parent)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    finally:
        if fd >= 0:
            os.close(fd)


def write_recovery_handle(path: Path, handle: RunHandle) -> None:
    """Publish an owner-only, fsynced job-bound supervisor handoff."""
    _write_payload(path, handle.model_dump(mode="json"), str(uuid4()))


def write_child_exit_proof(
    path: Path,
    *,
    runtime_state_path: Path,
    run_id: str,
    platform_job_id: UUID,
    child_pid: int,
    exit_code: int,
) -> None:
    """Publish proof only for the exact validated runtime the supervisor reaped."""
    canonical_run_id = str(UUID(run_id))
    record = read_runtime_record(runtime_state_path)
    if (
        record.run_id != canonical_run_id
        or record.pid != child_pid
        or record.pgid != child_pid
    ):
        raise ValueError("child exit does not match the durable runtime identity")
    payload: dict[str, object] = {
        "format": "ge-harbor-child-exit-v1",
        "platform_job_id": str(platform_job_id),
        "run_id": canonical_run_id,
        "pid": record.pid,
        "pgid": record.pgid,
        "start_identity": record.start_identity,
        "exit_code": exit_code,
        "terminal": True,
    }
    if path.exists() or path.is_symlink():
        try:
            existing = json.loads(path.read_text())
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("existing child-exit proof is invalid") from exc
        if existing != payload:
            raise ValueError("existing child-exit proof conflicts with this runtime")
        return
    _write_payload(path, payload, canonical_run_id)


@contextmanager
def _launch_lock(path: Path) -> Iterator[None]:
    """Serialize nonce claims and stale retirement across worker processes."""
    lock_path = path.with_name(f".{path.name}.launch.lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_launch_intent(path: Path) -> LaunchIntent:
    if path.is_symlink():
        raise ValueError("launch intent is a symlink")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise ValueError("launch intent is not owner-only")
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or set(value) != {
        "run_id",
        "status",
        "owner_pid",
        "owner_start_identity",
        "created_at",
    }:
        raise ValueError("launch intent has an invalid shape")
    run_id = value["run_id"]
    owner_pid = value["owner_pid"]
    owner_start_identity = value["owner_start_identity"]
    created_at = value["created_at"]
    if not isinstance(run_id, str) or value["status"] != "launching":
        raise ValueError("launch intent identity is invalid")
    UUID(run_id)
    if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0:
        raise ValueError("launch owner pid is invalid")
    if not isinstance(owner_start_identity, str) or not owner_start_identity.strip():
        raise ValueError("launch owner identity is invalid")
    if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
        raise ValueError("launch timestamp is invalid")
    return LaunchIntent(
        run_id=run_id,
        owner_pid=owner_pid,
        owner_start_identity=owner_start_identity,
        created_at=float(created_at),
    )


def _current_launch_intent(run_id: str) -> LaunchIntent:
    canonical_run_id = str(UUID(run_id))
    pid = os.getpid()
    identity = process_start_identity(pid)
    if identity is None:
        raise RuntimeError("could not capture launch owner process identity")
    return LaunchIntent(
        run_id=canonical_run_id,
        owner_pid=pid,
        owner_start_identity=identity,
        created_at=time.time(),
    )


def _publish_launch_intent(path: Path, intent: LaunchIntent) -> None:
    _write_payload(
        path,
        asdict(intent) | {"status": "launching"},
        intent.run_id,
    )


def _unlink_durable(path: Path) -> None:
    path.unlink(missing_ok=True)
    _sync_directory(path.parent)


def write_launch_intent(path: Path, run_id: str) -> None:
    """Publish an owner-bound, pre-Popen boundary for an interrupted launch."""
    intent = _current_launch_intent(run_id)
    with _launch_lock(path):
        _publish_launch_intent(path, intent)


def claim_launch_intent(path: Path, run_id: str) -> bool:
    """Advance one exact launch nonce, or refuse a retired/stale supervisor."""
    canonical_run_id = str(UUID(run_id))
    with _launch_lock(path):
        try:
            current = _read_launch_intent(path)
        except (OSError, UnicodeError, ValueError):
            return False
        if current.run_id != canonical_run_id:
            return False
        _publish_launch_intent(path, _current_launch_intent(canonical_run_id))
        return True


def abandon_launch_intent(path: Path, run_id: str) -> bool:
    """Retire only a nonce still owned by this process after spawn failure."""
    canonical_run_id = str(UUID(run_id))
    return abandon_owned_launch_intent(path, run_id=canonical_run_id)


def abandon_owned_launch_intent(path: Path, *, run_id: str | None = None) -> bool:
    """Retire launch state only when this exact process still owns it."""
    owner_pid = os.getpid()
    owner_identity = process_start_identity(owner_pid)
    with _launch_lock(path):
        try:
            current = _read_launch_intent(path)
        except (OSError, UnicodeError, ValueError):
            return False
        if (
            (run_id is not None and current.run_id != run_id)
            or current.owner_pid != owner_pid
            or current.owner_start_identity != owner_identity
        ):
            return False
        _unlink_durable(path)
        return True


def _write_record(path: Path, record: RuntimeRecord) -> None:
    """Atomically replace launch intent with the durable runtime identity."""
    with _launch_lock(path):
        intent = _read_launch_intent(path)
        if intent.run_id != record.run_id:
            raise RuntimeError("runtime launch nonce was retired or replaced")
        _write_payload(path, asdict(record), record.run_id)


def read_runtime_record(path: Path) -> RuntimeRecord:
    """Read and strictly validate a trusted local runtime record."""
    if path.is_symlink():
        raise ValueError("runtime record is a symlink")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise ValueError("runtime record is not owner-only")
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or set(value) != {
        "run_id",
        "pid",
        "pgid",
        "start_identity",
    }:
        raise ValueError("runtime record has an invalid shape")
    run_id = value["run_id"]
    pid = value["pid"]
    pgid = value["pgid"]
    start_identity = value["start_identity"]
    if not isinstance(run_id, str):
        raise ValueError("runtime run id is invalid")
    UUID(run_id)
    if (
        isinstance(pid, bool)
        or not isinstance(pid, int)
        or isinstance(pgid, bool)
        or not isinstance(pgid, int)
        or pid <= 0
        or pgid != pid
    ):
        raise ValueError("runtime process identity is invalid")
    if not isinstance(start_identity, str) or not start_identity.strip():
        raise ValueError("runtime start identity is invalid")
    return RuntimeRecord(
        run_id=run_id,
        pid=pid,
        pgid=pgid,
        start_identity=start_identity,
    )


def launch_intent_remaining(
    path: Path, *, timeout_seconds: float = LAUNCH_INTENT_TIMEOUT_SECONDS
) -> float | None:
    """Return the existing launch-intent expiry delay, or None for other records."""
    try:
        intent = _read_launch_intent(path)
    except (OSError, UnicodeError, ValueError):
        return None
    return max(0.0, timeout_seconds - (time.time() - intent.created_at))


def _single_stage(path: Path) -> tuple[Path, str] | None:
    """The one staged file beside *path* and the run id in its name, else None."""
    staged_files = list(path.parent.glob(f".{path.name}.*.tmp"))
    if len(staged_files) != 1 or staged_files[0].is_symlink():
        return None
    stage_run_id = staged_files[0].name[len(f".{path.name}.") : -len(".tmp")]
    try:
        canonical = str(UUID(stage_run_id)) == stage_run_id
    except ValueError:
        return None
    return (staged_files[0], stage_run_id) if canonical else None


def observed_stage_nonce(path: Path) -> str | None:
    """The launch nonce of the stage a caller sees beside *path*, for recovery to
    compare under `_launch_lock`; None when there is no single valid stage."""
    stage = _single_stage(path)
    return None if stage is None else stage[1]


def _intent_run_id(path: Path) -> str | None:
    """The launch nonce *path* holds as a valid launch intent, else None."""
    try:
        return _read_launch_intent(path).run_id
    except (OSError, UnicodeError, ValueError):
        return None


def _recover_staged_under_lock(path: Path, nonce: str | None) -> None:
    """Under `_launch_lock`, rename the launch intent for *nonce*, the stage a caller
    saw, over that stage to revoke it, then remove the stage; all else stands."""
    stage = _single_stage(path)
    if stage is None or stage[1] != nonce:
        return
    staged = stage[0]
    if _intent_run_id(path) == nonce:
        # The intent's bytes become the stage in one rename: the revoked nonce
        # survives a crash here until the stage is removed.
        os.replace(path, staged)
        _sync_directory(path.parent)
    elif _intent_run_id(staged) != nonce or path.exists() or path.is_symlink():
        return
    _unlink_durable(staged)


def try_recover_staged_publication(path: Path, nonce: str | None) -> bool:
    """Recover the stage for *nonce* non-blockingly under `_launch_lock`; returns False
    only while a live writer holds the lock."""
    lock_path = path.with_name(f".{path.name}.launch.lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            _recover_staged_under_lock(path, nonce)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def recover_staged_publication_blocking(path: Path, nonce: str | None) -> None:
    """Wait on `_launch_lock` until the active writer commits or dies, then recover
    the stage for *nonce* under the same lock."""
    with _launch_lock(path):
        _recover_staged_under_lock(path, nonce)


def runtime_state(
    path: Path, *, launch_intent_timeout_seconds: float = LAUNCH_INTENT_TIMEOUT_SECONDS
) -> RuntimeState:
    """Prove the recorded group active/inactive, or fail closed as unknown."""
    staged_publication = any(path.parent.glob(f".{path.name}.*.tmp"))
    if not path.exists() and not path.is_symlink():
        # An interrupted first publication may belong to a child that crossed
        # the launch boundary. Without a canonical record it is never evidence
        # of shutdown and must remain nonlaunchable.
        return RuntimeState.UNKNOWN if staged_publication else RuntimeState.INACTIVE
    try:
        record = read_runtime_record(path)
    except (OSError, UnicodeError, ValueError):
        if staged_publication:
            # A staged replacement beside a launch intent may be the runtime
            # identity handoff. Never age that intent out underneath it.
            return RuntimeState.UNKNOWN
        with _launch_lock(path):
            try:
                intent = _read_launch_intent(path)
            except (OSError, UnicodeError, ValueError):
                return RuntimeState.UNKNOWN
            current_identity = process_start_identity(intent.owner_pid)
            if current_identity == intent.owner_start_identity:
                return RuntimeState.UNKNOWN
            if time.time() - intent.created_at < launch_intent_timeout_seconds:
                return RuntimeState.UNKNOWN
            # Claimants take the same lock and must still find this exact nonce.
            # Removing it before reporting INACTIVE makes a delayed old stage
            # exit rather than launching beside the retry.
            _unlink_durable(path)
            return RuntimeState.INACTIVE

    try:
        os.killpg(record.pgid, 0)
    except ProcessLookupError:
        return RuntimeState.INACTIVE
    except (PermissionError, OSError):
        return RuntimeState.UNKNOWN

    current_identity = process_start_identity(record.pid)
    if current_identity is None:
        try:
            os.kill(record.pid, 0)
        except ProcessLookupError:
            # The recorded leader exited, but another member still keeps its
            # process group alive. There is no PID identity left to mismatch;
            # the group itself is authoritative evidence of active work.
            return RuntimeState.ACTIVE
        except (PermissionError, OSError):
            return RuntimeState.UNKNOWN
        return RuntimeState.UNKNOWN
    if current_identity != record.start_identity:
        return RuntimeState.UNKNOWN
    return RuntimeState.ACTIVE


def signal_runtime(path: Path, signum: int) -> bool:
    """Signal only the exact recorded process identity, never a reused pgid."""
    try:
        record = read_runtime_record(path)
    except (OSError, UnicodeError, ValueError):
        return False
    current_identity = process_start_identity(record.pid)
    if current_identity is None or current_identity != record.start_identity:
        return False
    try:
        os.killpg(record.pgid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-state", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--harbor-bin", type=Path, required=True)
    parser.add_argument("harbor_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    run_id = str(UUID(args.run_id))
    pid = os.getpid()
    pgid = os.getpgrp()
    if pid != pgid:
        raise RuntimeError("Harbor runtime wrapper is not its session leader")
    identity = process_start_identity(pid)
    if identity is None:
        raise RuntimeError("could not capture Harbor process start identity")
    _write_record(
        args.runtime_state,
        RuntimeRecord(
            run_id=run_id,
            pid=pid,
            pgid=pgid,
            start_identity=identity,
        ),
    )

    harbor_args = list(args.harbor_args)
    if harbor_args[:1] == ["--"]:
        harbor_args.pop(0)
    os.execv(str(args.harbor_bin), [str(args.harbor_bin), *harbor_args])
    raise AssertionError("os.execv returned")  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
