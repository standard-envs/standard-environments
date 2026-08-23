"""Copied Harbor plugin that validates the platform-owned state boundary.

This module is loaded by Harbor from an isolated per-job copy. Keep its runtime
imports limited to the standard library and Harbor: the configured Harbor
interpreter must not need ``ge_core`` in order to attach the plugin.
"""

import asyncio
import contextlib
import os
import re
import stat
import subprocess

from harbor.models.job.plugin import BaseJobPlugin

_RETRY_EXCLUSION = "EvidenceIsolationUnavailable"
_REPLACEMENT_PREFIX = "verifier-replacement-"
_QUARANTINE_PREFIX = "verifier-quarantine-"
_STATUS_PREFIX = "isolation-status-"
_CANCELLATION_PREFIX = "cancellation-status-"
_STATUS_SUFFIX = ".json"
_CANCELLATION_PAYLOAD = b'{"authority":"absent","reason":"trial_cancelled"}\n'
_PROVIDER_ABSENT = "absent"
_PROVIDER_LIVE = "live"
_PROVIDER_UNKNOWN = "unknown"
_PROVIDER_PROBE_TIMEOUT_SECONDS = 10
_DOCKER_CLIENT_ENV_NAMES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_CONFIG",
)
_STATUS_PAYLOADS = {
    "agent_session_absence_unproven": (
        b'{"authority":"invalid","reason":"agent_session_absence_unproven"}\n'
    ),
    "verifier_isolation_unproven": (
        b'{"authority":"invalid","reason":"verifier_isolation_unproven"}\n'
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

    def rotate(self, event) -> None:
        if not _is_supported(event):
            return

        replacement_name, quarantine_name, status_name = _trial_state_names(event)
        output_dir = os.path.abspath(os.fspath(event.config.trials_dir))
        verifier_dir = os.path.join(output_dir, event.config.trial_name, "verifier")
        replacement = os.path.join(self._state_path, replacement_name)
        quarantine = os.path.join(self._state_path, quarantine_name)
        if os.path.commonpath((self._state_path, output_dir)) == output_dir:
            self._record_invalid(status_name, "verifier_isolation_unproven")
            return
        if (
            self._ops.provider_session_state(_agent_provider_session(event))
            != _PROVIDER_ABSENT
        ):
            self._record_invalid(status_name, "agent_session_absence_unproven")
            return

        try:
            self._ops.mkdir(replacement)
            if (
                self._ops.stat(replacement).st_dev
                != self._ops.stat(verifier_dir).st_dev
            ):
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

    def _discard_replacement(self, replacement: str) -> None:
        with contextlib.suppress(OSError):
            self._ops.rmdir(replacement)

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


def _trial_state_names(event) -> tuple[str, str, str]:
    trial_id = str(event.trial_id)
    return (
        f"{_REPLACEMENT_PREFIX}{trial_id}",
        f"{_QUARANTINE_PREFIX}{trial_id}",
        f"{_STATUS_PREFIX}{trial_id}{_STATUS_SUFFIX}",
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


def _is_supported(event) -> bool:
    lock = event.lock
    environment_type = getattr(lock.environment.type, "value", lock.environment.type)
    verifier_mode = getattr(
        lock.verifier.environment_mode, "value", lock.verifier.environment_mode
    )
    return (
        environment_type == "docker"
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
