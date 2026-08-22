"""Copied Harbor plugin that validates the platform-owned state boundary.

This module is loaded by Harbor from an isolated per-job copy. Keep its runtime
imports limited to the standard library and Harbor: the configured Harbor
interpreter must not need ``ge_core`` in order to attach the plugin.
"""

import os
import stat

from harbor.models.job.plugin import BaseJobPlugin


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

    async def on_job_start(self, job) -> None:
        del job
        _validate_directory(self._descriptor, expected=self._identity)
        _validate_files(self._descriptor)
        _validate_path(self._path, self._identity)

    async def on_job_end(self, job_result) -> None:
        del job_result
        descriptor, self._descriptor = self._descriptor, -1
        if descriptor >= 0:
            os.close(descriptor)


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
