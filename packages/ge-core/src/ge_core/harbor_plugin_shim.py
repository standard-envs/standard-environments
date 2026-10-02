"""Copied Harbor plugin that validates the platform-owned state boundary.

This module is loaded by Harbor from an isolated per-job copy. Keep its runtime
imports limited to the standard library and Harbor: the configured Harbor
interpreter must not need ``ge_core`` in order to attach the plugin.
"""

import asyncio
import contextlib
import json
import os
import re
import stat
import subprocess
import sys

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.job.plugin import BaseJobPlugin

#: Set by the platform runner on hosts it owns (Batch VMs): Harbor's nftables
#: probe would pull a Docker Hub image, and the platform never contacts Docker Hub.
_EGRESS_KERNEL_SUPPORT_ENV = "GE_HARBOR_EGRESS_KERNEL_SUPPORT"
_EGRESS_KERNEL_SUPPORT_ASSUMED = "assumed"


def _assume_egress_kernel_support() -> bool:
    if os.environ.get(_EGRESS_KERNEL_SUPPORT_ENV) != _EGRESS_KERNEL_SUPPORT_ASSUMED:
        return False
    DockerEnvironment._egress_control_kernel_support = staticmethod(lambda: True)
    return True


_assume_egress_kernel_support()

_RETRY_EXCLUSION = "EvidenceIsolationUnavailable"
_REPLACEMENT_PREFIX = "verifier-replacement-"
_QUARANTINE_PREFIX = "verifier-quarantine-"
_STATUS_PREFIX = "isolation-status-"
_ROTATION_PREFIX = "rotation-status-"
_ROTATION_FORMAT = "ge-harbor-verifier-rotation-v1"
_CANCELLATION_PREFIX = "cancellation-status-"
_STATUS_SUFFIX = ".json"
_CANCELLATION_PAYLOAD = b'{"authority":"absent","reason":"trial_cancelled"}\n'
_PROVIDER_ABSENT = "absent"
_PROVIDER_LIVE = "live"
_PROVIDER_UNKNOWN = "unknown"
_PROVIDER_PROBE_TIMEOUT_SECONDS = 10
#: Providers whose agent-session absence this plugin can prove.
_SUPPORTED_ENVIRONMENT_TYPES = frozenset({"docker", "ec2"})
_MAX_PREFLIGHT_ENTRIES = 1_024
_MAX_PREFLIGHT_DEPTH = 32
_MAX_PREFLIGHT_ALLOCATED_BYTES = 16 * 1024 * 1024
_DOCKER_CLIENT_ENV_NAMES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_CONFIG",
    "DOCKER_DEFAULT_PLATFORM",
)
_STATUS_PAYLOADS = {
    "agent_session_absence_unproven": (
        b'{"authority":"invalid","reason":"agent_session_absence_unproven"}\n'
    ),
    "verifier_isolation_unproven": (
        b'{"authority":"invalid","reason":"verifier_isolation_unproven"}\n'
    ),
    "verifier_resource_bounds_exceeded": (
        b'{"authority":"invalid","reason":"verifier_resource_bounds_exceeded"}\n'
    ),
    "isolation_unavailable": (
        b'{"authority":"invalid","reason":"isolation_unavailable"}\n'
    ),
}


class EvidenceIsolationUnavailable(RuntimeError):
    """The original verifier path could not be restored after rotation failed."""


def _docker_client_environment() -> dict[str, str]:
    environment = {"PATH": os.environ.get("PATH", os.defpath)}
    environment.update(
        {
            name: os.environ[name]
            for name in _DOCKER_CLIENT_ENV_NAMES
            if name in os.environ
        }
    )
    return environment


class _FilesystemOps:
    """Private real operations; production never accepts an alternate instance."""

    def mkdir(self, path: str) -> None:
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)

    def rename(self, source: str, destination: str) -> None:
        os.rename(source, destination)

    def rmdir(self, path: str) -> None:
        os.rmdir(path)

    def stat(self, path: str):
        return os.stat(path, follow_symlinks=False)

    def provider_session_state(self, session_id: str) -> str:
        try:
            result = subprocess.run(
                [
                    "docker",
                    "ps",
                    "--quiet",
                    "--filter",
                    f"label=com.docker.compose.project={session_id}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=_docker_client_environment(),
                timeout=_PROVIDER_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return _PROVIDER_UNKNOWN
        if result.returncode != 0:
            return _PROVIDER_UNKNOWN
        return _PROVIDER_LIVE if result.stdout.strip() else _PROVIDER_ABSENT

    def ec2_session_state(self, session_id: str, kwargs) -> str:
        """Ask AWS, through a `ge_core` subprocess, whether the session has a VM."""
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ge_core.ec2_session_probe",
                    "--session",
                    session_id,
                    "--region",
                    str(kwargs["region"]),
                    "--role-arn",
                    str(kwargs["aws_role_arn"]),
                    "--audience",
                    str(kwargs["aws_web_identity_audience"]),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"PATH": os.environ.get("PATH", os.defpath)},
                timeout=_PROVIDER_PROBE_TIMEOUT_SECONDS * 3,
                check=False,
            )
        except (KeyError, OSError, subprocess.TimeoutExpired):
            return _PROVIDER_UNKNOWN
        answer = result.stdout.strip()
        if result.returncode == 0 and answer in (b"live", b"absent"):
            return answer.decode()
        return _PROVIDER_UNKNOWN

    def write_status(self, directory: int, name: str, payload: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
        descriptor = os.open(name, flags, 0o600, dir_fd=directory)
        try:
            written = 0
            while written < len(payload):
                amount = os.write(descriptor, payload[written:])
                if amount <= 0:
                    raise OSError("isolation status write made no progress")
                written += amount
            os.fsync(descriptor)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size != len(payload)
            ):
                raise PermissionError("isolation status is not private regular state")
        finally:
            os.close(descriptor)


class _RotationCore:
    """Rotate one supported verifier without exposing a runtime operations seam."""

    def __init__(self, state_path: str, state_descriptor: int) -> None:
        self._state_path = state_path
        self._state_descriptor = state_descriptor
        self._ops = _FilesystemOps()
        self._preflight_entries = 0
        self._preflight_allocated_bytes = 0

    def _preflight_tree(self, path: str):
        """Bound one no-follow tree walk against the remaining job-wide budget."""

        flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
        try:
            root = os.open(path, flags)
        except OSError:
            return None

        def account(metadata):
            if self._preflight_entries >= _MAX_PREFLIGHT_ENTRIES:
                return False
            allocated = metadata.st_blocks * 512
            if (
                allocated < 0
                or self._preflight_allocated_bytes + allocated
                > _MAX_PREFLIGHT_ALLOCATED_BYTES
            ):
                return False
            self._preflight_entries += 1
            self._preflight_allocated_bytes += allocated
            return True

        def visit(directory: int, depth: int):
            with os.scandir(directory) as entries:
                for entry in entries:
                    if self._preflight_entries >= _MAX_PREFLIGHT_ENTRIES:
                        return False
                    metadata = os.stat(
                        entry.name, dir_fd=directory, follow_symlinks=False
                    )
                    if not account(metadata):
                        return False
                    if stat.S_ISDIR(metadata.st_mode):
                        child_depth = depth + 1
                        if child_depth > _MAX_PREFLIGHT_DEPTH:
                            return False
                        child = os.open(entry.name, flags, dir_fd=directory)
                        try:
                            opened = os.fstat(child)
                            if (
                                opened.st_dev,
                                opened.st_ino,
                                opened.st_mode,
                            ) != (
                                metadata.st_dev,
                                metadata.st_ino,
                                metadata.st_mode,
                            ) or not visit(child, child_depth):
                                return False
                        finally:
                            os.close(child)
            return True

        try:
            metadata = os.fstat(root)
            if not stat.S_ISDIR(metadata.st_mode) or not account(metadata):
                return None
            if not visit(root, 0):
                return None
            return metadata.st_dev, metadata.st_ino, metadata.st_mode
        except OSError:
            return None
        finally:
            os.close(root)

    def rotate(self, event) -> None:
        if not _is_supported(event):
            return

        (
            replacement_name,
            quarantine_name,
            status_name,
            rotation_name,
        ) = _trial_state_names(event)
        output_dir = os.path.abspath(os.fspath(event.config.trials_dir))
        verifier_dir = os.path.join(output_dir, event.config.trial_name, "verifier")
        replacement = os.path.join(self._state_path, replacement_name)
        quarantine = os.path.join(self._state_path, quarantine_name)
        if os.path.commonpath((self._state_path, output_dir)) == output_dir:
            self._record_invalid(status_name, "verifier_isolation_unproven")
            return
        if _agent_session_state(self._ops, event) != _PROVIDER_ABSENT:
            self._record_invalid(status_name, "agent_session_absence_unproven")
            return

        preflight_identity = self._preflight_tree(verifier_dir)
        if preflight_identity is None:
            self._record_invalid(status_name, "verifier_resource_bounds_exceeded")
            return

        try:
            verifier_metadata = self._ops.stat(verifier_dir)
            if (
                verifier_metadata.st_dev,
                verifier_metadata.st_ino,
                verifier_metadata.st_mode,
            ) != preflight_identity:
                self._record_invalid(status_name, "verifier_resource_bounds_exceeded")
                return
            self._ops.mkdir(replacement)
            if self._ops.stat(replacement).st_dev != verifier_metadata.st_dev:
                self._discard_replacement(replacement)
                self._record_invalid(status_name, "verifier_isolation_unproven")
                return
            self._ops.rename(verifier_dir, quarantine)
        except OSError:
            self._discard_replacement(replacement)
            self._record_invalid(status_name, "verifier_isolation_unproven")
            return

        try:
            self._ops.rename(replacement, verifier_dir)
        except OSError:
            try:
                self._ops.rename(quarantine, verifier_dir)
            except OSError:
                self._discard_replacement(replacement)
                self._record_invalid(status_name, "isolation_unavailable")
                raise EvidenceIsolationUnavailable from None
            self._discard_replacement(replacement)
            self._record_invalid(status_name, "verifier_isolation_unproven")
            return
        self._record_rotation(rotation_name, event, verifier_dir, quarantine_name)

    def _discard_replacement(self, replacement: str) -> None:
        with contextlib.suppress(OSError):
            self._ops.rmdir(replacement)

    def _record_rotation(
        self, rotation_name: str, event, verifier_dir: str, quarantine_name: str
    ) -> None:
        """Record that this trial's verifier scope was replaced before it ran.

        Every other status this core writes describes a *failure*, which left the
        reader inferring rotation success from the absence of one. That is the
        same shape as reading "the topology divert did not fire" as a topology
        confirmation, and it is wrong for the same reason: an output tree whose
        verifier directory the graded agent had already written into is
        indistinguishable, after the fact, from one the verifier alone produced.

        So success gets its own record, and the record names the thing that makes
        it checkable later: the device and inode of the freshly created directory
        now standing at the observed scope. The reader compares those against the
        directory it is about to believe. A verifier scope swapped after rotation
        no longer matches, and one that was never rotated has no record at all.

        The quarantine name is carried so the pre-rotation tree stays traceable
        from the receipt; it is R8's own bounded per-trial path and nothing here
        reads it.

        Writing is best-effort in exactly the sense the other status writes are:
        rotation has already succeeded and the verifier must run either way. A
        receipt that could not be written costs the run its attestation, never
        its correctness.
        """
        try:
            metadata = self._ops.stat(verifier_dir)
        except OSError:
            return
        payload = (
            json.dumps(
                {
                    "format": _ROTATION_FORMAT,
                    "trial_id": str(event.trial_id),
                    "trial_name": str(event.config.trial_name),
                    "quarantine_name": quarantine_name,
                    "verifier_device": metadata.st_dev,
                    "verifier_inode": metadata.st_ino,
                },
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode()
        with contextlib.suppress(OSError):
            self._ops.write_status(self._state_descriptor, rotation_name, payload)

    def _record_invalid(self, status_name: str, reason: str) -> None:
        with contextlib.suppress(OSError):
            self._ops.write_status(
                self._state_descriptor, status_name, _STATUS_PAYLOADS[reason]
            )

    def _record_cancellation(self, event) -> None:
        with contextlib.suppress(OSError):
            self._ops.write_status(
                self._state_descriptor,
                _cancellation_state_name(event),
                _CANCELLATION_PAYLOAD,
            )


def _required_open_flag(name: str, unavailable: str) -> int:
    value = getattr(os, name, None)
    if not isinstance(value, int) or not value:
        raise RuntimeError(unavailable)
    return value


_O_DIRECTORY = _required_open_flag(
    "O_DIRECTORY", "required directory-open flag is unavailable"
)
_O_NOFOLLOW = _required_open_flag(
    "O_NOFOLLOW", "required no-follow flag is unavailable"
)


class PlatformEvidencePlugin(BaseJobPlugin):
    """Fail closed unless the only plugin argument names valid private state."""

    def __init__(self, *, state_path: str) -> None:
        path = os.path.abspath(state_path)
        if path != state_path:
            raise ValueError("plugin state path must be absolute")
        flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
        descriptor = os.open(path, flags)
        try:
            identity = _validate_directory(descriptor)
            _validate_files(descriptor)
            _validate_path(path, identity)
        except BaseException:
            os.close(descriptor)
            raise
        self._path = path
        self._descriptor = descriptor
        self._identity = identity
        self._rotation = _RotationCore(path, descriptor)
        self._attached = False

    async def on_job_start(self, job) -> None:
        _validate_directory(self._descriptor, expected=self._identity)
        _validate_files(self._descriptor)
        _validate_path(self._path, self._identity)
        if self._attached:
            return
        exclusions = job.config.retry.exclude_exceptions
        if exclusions is None:
            job.config.retry.exclude_exceptions = {_RETRY_EXCLUSION}
        else:
            exclusions.add(_RETRY_EXCLUSION)
        job.on_verification_started(self._on_verification_started)
        job.on_trial_cancelled(self._on_trial_cancelled)
        self._attached = True

    async def _on_verification_started(self, event) -> None:
        try:
            _validate_directory(self._descriptor, expected=self._identity)
            _validate_path(self._path, self._identity)
        except Exception:
            status_name = _trial_state_names(event)[2]
            self._rotation._record_invalid(status_name, "verifier_isolation_unproven")
            return
        await asyncio.to_thread(self._rotation.rotate, event)

    async def _on_trial_cancelled(self, event) -> None:
        try:
            _validate_directory(self._descriptor, expected=self._identity)
            _validate_path(self._path, self._identity)
        except Exception:
            return
        self._rotation._record_cancellation(event)

    async def on_job_end(self, job_result) -> None:
        del job_result
        descriptor, self._descriptor = self._descriptor, -1
        if descriptor >= 0:
            os.close(descriptor)


def _trial_state_names(event) -> tuple[str, str, str, str]:
    trial_id = str(event.trial_id)
    return (
        f"{_REPLACEMENT_PREFIX}{trial_id}",
        f"{_QUARANTINE_PREFIX}{trial_id}",
        f"{_STATUS_PREFIX}{trial_id}{_STATUS_SUFFIX}",
        f"{_ROTATION_PREFIX}{trial_id}{_STATUS_SUFFIX}",
    )


def _cancellation_state_name(event) -> str:
    return f"{_CANCELLATION_PREFIX}{event.trial_id}{_STATUS_SUFFIX}"


def _docker_compose_project_name(session_id: str) -> str:
    name = session_id.lower()
    if not re.match(r"^[a-z0-9]", name):
        name = "0" + name
    return re.sub(r"[^a-z0-9_-]", "-", name)


def _agent_provider_session(event) -> str:
    return _docker_compose_project_name(f"{event.config.trial_name}__env")


def _environment_type(event):
    """The trial lock's Harbor environment type, as its plain string value."""
    environment = event.lock.environment
    return getattr(environment.type, "value", environment.type)


def _agent_session_state(ops, event) -> str:
    """Ask the agent environment's own provider whether its session still exists."""
    if _environment_type(event) == "ec2":
        session_id = f"{event.config.trial_name}__env"
        return ops.ec2_session_state(session_id, event.lock.environment.kwargs)
    return ops.provider_session_state(_agent_provider_session(event))


def _is_supported(event) -> bool:
    lock = event.lock
    environment_type = _environment_type(event)
    # Harbor resolves the verifier mode per step and records the result on the
    # trial, leaving it None exactly when the mode is a per-step decision. The
    # trial-level lock field is not a safe substitute: a stepped run writes its
    # sidecars under steps/{name}/verifier, not the root scope this observer
    # rotates, so a lock that happens to name a trial-level mode must not make
    # such a run supported.
    resolved_mode = event.result.verifier_environment_mode
    verifier_mode = getattr(resolved_mode, "value", resolved_mode)
    return (
        environment_type in _SUPPORTED_ENVIRONMENT_TYPES
        and verifier_mode == "separate"
        and not lock.install_only
        and not lock.verifier.disable
        and lock.source_trial is None
    )


def _validate_directory(descriptor: int, expected=None):
    metadata = os.fstat(descriptor)
    identity = (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_uid,
        stat.S_IMODE(metadata.st_mode),
    )
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("plugin state is not a directory")
    if metadata.st_uid != os.geteuid() or identity[3] != 0o700:
        raise PermissionError("plugin state directory is not owner-only")
    if expected is not None and identity != expected:
        raise RuntimeError("plugin state directory identity changed")
    return identity


def _validate_files(directory: int) -> None:
    names = os.listdir(directory)
    if not names:
        raise ValueError("plugin state directory is empty")
    for name in names:
        flags = os.O_RDONLY | _O_NOFOLLOW
        descriptor = os.open(name, flags, dir_fd=directory)
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size == 0
            ):
                raise PermissionError("plugin state file is not private regular state")
        finally:
            os.close(descriptor)


def _validate_path(path: str, expected) -> None:
    metadata = os.stat(path, follow_symlinks=False)
    actual = (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_uid,
        stat.S_IMODE(metadata.st_mode),
    )
    if not stat.S_ISDIR(metadata.st_mode) or actual != expected:
        raise RuntimeError("plugin state pathname no longer names the opened directory")
