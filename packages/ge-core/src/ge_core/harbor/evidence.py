"""Fail-closed filesystem classification for Harbor criterion evidence.

This is deliberately only the pre-activation scaffold.  It recognizes the
platform-owned reference envelope used to exercise the current terminal caller,
but it cannot publish trusted evidence.  Rotation, receipt validation, and
trust activation remain later ticket-106 rungs.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast
from uuid import UUID

from ge_core.harbor.provider_liveness import docker_client_environment

EvidenceAuthority = Literal["legacy_unverified", "absent", "invalid"]
EvidenceInvalidReason = Literal[
    "agent_session_absence_unproven",
    "verifier_session_absence_unproven",
    "verifier_isolation_unproven",
    "verifier_resource_bounds_exceeded",
    "observation_failed",
    "isolation_unavailable",
    "artifact_identity_mismatch",
    "artifact_hmac_mismatch",
]
EvidenceAbsentReason = Literal["trial_cancelled"]
EvidenceReason = EvidenceInvalidReason | EvidenceAbsentReason


@dataclass(frozen=True, slots=True)
class EvidenceCleanupResult:
    """One bounded GC pass, including whether retry made useful progress."""

    complete: bool
    progressed: bool
    provider_blocked: bool = False


_REFERENCE_FORMAT = "ge-reference-harbor-envelope-v1"
_CANCELLATION_PAYLOAD = b'{"authority":"absent","reason":"trial_cancelled"}\n'
_RESOURCE_REFUSAL_PAYLOAD = (
    b'{"authority":"invalid","reason":"verifier_resource_bounds_exceeded"}\n'
)
_REFERENCE_FILES = {
    "run-binding.json",
    "hmac.key",
    "end-observation.json",
    "child-exit.json",
}
_ARTIFACT_NAMES = {"reward.json", "reward-details.json", "reward-errors.json"}
_MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_TRIALS = 8_192
_MAX_VERIFIER_ENV_SESSION_ID_LEN = 63
_PROVIDER_PROBE_TIMEOUT_SECONDS = 10
_GC_MAX_REMOVALS = 64
_GC_MAX_SECONDS = 0.05
_GC_MAX_STATE_ENTRIES = 4 * _MAX_TRIALS + 8
_QUARANTINE_PREFIX = "verifier-quarantine-"


@dataclass(frozen=True, slots=True)
class FilesystemEvidence:
    """How sidecar-derived evidence at one Harbor output root may be consumed."""

    authority: EvidenceAuthority
    reason: EvidenceReason | None
    sidecars_allowed: bool


class _Ops(Protocol):
    """Private port for fallible filesystem operations used by later rungs."""

    def exists(self, path: Path) -> bool: ...

    def read_bytes(self, path: Path) -> bytes: ...

    def lstat(self, path: Path) -> os.stat_result: ...

    def provider_session_state(
        self, session_id: str
    ) -> Literal["absent", "live", "unknown"]: ...


class _RealOps:
    def __init__(self) -> None:
        self._live_provider_sessions: set[str] | None = None
        self._provider_state_unknown = False

    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        return path.read_bytes()

    def lstat(self, path: Path) -> os.stat_result:
        return path.lstat()

    def provider_session_state(
        self, session_id: str
    ) -> Literal["absent", "live", "unknown"]:
        if self._live_provider_sessions is None and not self._provider_state_unknown:
            try:
                result = subprocess.run(
                    [
                        "docker",
                        "ps",
                        "--format",
                        '{{.Label "com.docker.compose.project"}}',
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=docker_client_environment(),
                    timeout=_PROVIDER_PROBE_TIMEOUT_SECONDS,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                self._provider_state_unknown = True
            else:
                if result.returncode == 0:
                    try:
                        self._live_provider_sessions = {
                            line.decode().strip()
                            for line in result.stdout.splitlines()
                            if line.strip()
                        }
                    except UnicodeError:
                        self._provider_state_unknown = True
                else:
                    self._provider_state_unknown = True
        if self._provider_state_unknown:
            return "unknown"
        assert self._live_provider_sessions is not None
        return "live" if session_id in self._live_provider_sessions else "absent"


class _ObservationRotationCore:
    """Non-publishing core onto which observation and rotation are serialized."""

    def __init__(self, ops: _Ops) -> None:
        self._ops = ops

    def _read_reference_object(self, path: Path) -> dict[str, object] | None:
        try:
            value = json.loads(self._ops.read_bytes(path))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _has_agent_complete_precondition(
        self, state_dir: Path, expected_platform_job_id: UUID | None
    ) -> bool:
        if expected_platform_job_id is None:
            return False
        envelope = self._read_reference_object(state_dir / "reference-envelope.json")
        binding = self._read_reference_object(state_dir / "run-binding.json")
        if envelope is None or binding is None:
            return False
        files = envelope.get("files")
        if (
            envelope.get("format") != _REFERENCE_FORMAT
            or not isinstance(files, dict)
            or set(files) != _REFERENCE_FILES
            or any(
                not isinstance(digest, str)
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
                for digest in files.values()
            )
        ):
            return False
        platform_value = binding.get("platform_job_id")
        harbor_value = binding.get("harbor_job_id")
        nonce_value = binding.get("launch_nonce")
        if not (
            isinstance(platform_value, str)
            and isinstance(harbor_value, str)
            and isinstance(nonce_value, str)
        ):
            return False
        try:
            platform_job_id = UUID(platform_value)
            UUID(harbor_value)
            UUID(nonce_value)
        except ValueError:
            return False
        return (
            binding.get("format") == _REFERENCE_FORMAT
            and platform_job_id == expected_platform_job_id
            and type(binding.get("output_device")) is int
            and type(binding.get("output_inode")) is int
            and (
                binding.get("receipt_digest") is None
                or isinstance(binding.get("receipt_digest"), str)
            )
        )

    def _index_observations(
        self, journal: dict[str, object]
    ) -> dict[UUID, dict[str, object]] | None:
        observations = journal.get("observations")
        if (
            journal.get("format") != _REFERENCE_FORMAT
            or not isinstance(observations, list)
            or len(observations) > _MAX_TRIALS
        ):
            return None
        indexed: dict[UUID, dict[str, object]] = {}
        for observation in observations:
            if not isinstance(observation, dict):
                return None
            raw_trial_id = observation.get("trial_id")
            if not isinstance(raw_trial_id, str):
                return None
            try:
                trial_id = UUID(raw_trial_id)
            except ValueError:
                return None
            if trial_id in indexed:
                return None
            indexed[trial_id] = observation
        return indexed

    def _provider_absence_reason(
        self, observation: dict[str, object]
    ) -> EvidenceInvalidReason | None:
        trial_name = observation.get("trial_name")
        if (
            not isinstance(trial_name, str)
            or not trial_name
            or Path(trial_name).name != trial_name
        ):
            return "observation_failed"
        agent_session, verifier_session = _provider_sessions(trial_name)
        if self._ops.provider_session_state(agent_session) != "absent":
            return "agent_session_absence_unproven"
        if self._ops.provider_session_state(verifier_session) != "absent":
            return "verifier_session_absence_unproven"
        return None

    def _artifact_mutation_reason(
        self,
        output_dir: Path,
        observation: dict[str, object],
        key: bytes,
    ) -> EvidenceInvalidReason | None:
        trial_name = observation.get("trial_name")
        artifacts = observation.get("artifacts")
        if (
            not isinstance(trial_name, str)
            or not trial_name
            or Path(trial_name).name != trial_name
            or not isinstance(artifacts, list)
        ):
            return "observation_failed"

        seen: set[str] = set()
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                return "observation_failed"
            relative = artifact.get("relative_path")
            identity = artifact.get("identity")
            expected_hmac = artifact.get("hmac_sha256")
            if (
                not isinstance(relative, str)
                or not isinstance(identity, dict)
                or not isinstance(expected_hmac, str)
            ):
                return "observation_failed"
            name = Path(relative).name
            expected_relative = f"{trial_name}/verifier/{name}"
            if (
                name not in _ARTIFACT_NAMES
                or relative != expected_relative
                or relative in seen
            ):
                return "observation_failed"
            seen.add(relative)
            identity_values = tuple(
                identity.get(field)
                for field in (
                    "device",
                    "inode",
                    "mode",
                    "links",
                    "size",
                    "mtime_ns",
                    "ctime_ns",
                )
            )
            if any(type(value) is not int for value in identity_values):
                return "observation_failed"
            expected_identity = cast(
                tuple[int, int, int, int, int, int, int], identity_values
            )
            (
                expected_device,
                expected_inode,
                expected_mode,
                expected_links,
                expected_size,
                _,
                _,
            ) = expected_identity
            if (
                not stat.S_ISREG(expected_mode)
                or expected_links != 1
                or expected_size < 0
                or expected_size > _MAX_ARTIFACT_BYTES
            ):
                return "observation_failed"

            path = output_dir / relative
            try:
                before = self._ops.lstat(path)
            except OSError:
                return "artifact_identity_mismatch"
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or (before.st_dev, before.st_ino, before.st_mode, before.st_nlink)
                != (
                    expected_device,
                    expected_inode,
                    expected_mode,
                    expected_links,
                )
            ):
                return "artifact_identity_mismatch"
            if before.st_size > _MAX_ARTIFACT_BYTES:
                return "artifact_hmac_mismatch"
            try:
                payload = self._ops.read_bytes(path)
                after = self._ops.lstat(path)
            except OSError:
                return "artifact_hmac_mismatch"
            if (
                _stat_identity(before) != _stat_identity(after)
                or len(payload) != before.st_size
            ):
                return "artifact_hmac_mismatch"
            actual_hmac = _artifact_hmac(key, relative, identity, payload)
            if not hmac.compare_digest(actual_hmac, expected_hmac):
                return "artifact_hmac_mismatch"
            if _stat_identity(after) != expected_identity:
                return "artifact_identity_mismatch"
        return None

    def inspect_batch(
        self,
        output_dir: Path,
        expected_platform_job_id: UUID | None,
        trial_ids: Iterable[UUID | None],
    ) -> dict[UUID | None, FilesystemEvidence]:
        unique_ids = tuple(dict.fromkeys(trial_ids))
        if not unique_ids:
            return {}
        state_dir = output_dir.parent / "platform-state"
        if not self._ops.exists(state_dir):
            return {
                trial_id: FilesystemEvidence("legacy_unverified", None, True)
                for trial_id in unique_ids
            }

        classified: dict[UUID | None, FilesystemEvidence] = {}
        pending: list[UUID | None] = []
        for trial_id in unique_ids:
            if trial_id is None:
                pending.append(trial_id)
                continue
            cancellation_path = state_dir / f"cancellation-status-{trial_id}.json"
            try:
                cancellation = self._ops.read_bytes(cancellation_path)
            except OSError:
                pending.append(trial_id)
            else:
                if cancellation == _CANCELLATION_PAYLOAD:
                    classified[trial_id] = FilesystemEvidence(
                        "absent", "trial_cancelled", False
                    )
                else:
                    pending.append(trial_id)
        if not pending:
            return classified

        # Any platform-state presence claims the platform-controlled lifecycle.
        # Missing, malformed, mismatched, and not-yet-validated state must not
        # downgrade to the compatibility path merely because it cannot parse.
        if not self._has_agent_complete_precondition(
            state_dir, expected_platform_job_id
        ):
            classified.update(
                {
                    trial_id: FilesystemEvidence(
                        "invalid", "verifier_isolation_unproven", False
                    )
                    for trial_id in pending
                }
            )
            return classified

        journal = self._read_reference_object(state_dir / "end-observation.json")
        if journal is None:
            failure = FilesystemEvidence("invalid", "observation_failed", False)
            classified.update({trial_id: failure for trial_id in pending})
            return classified
        observations = self._index_observations(journal)
        if observations is None:
            failure = FilesystemEvidence("invalid", "observation_failed", False)
            classified.update({trial_id: failure for trial_id in pending})
            return classified
        pending_ids = [trial_id for trial_id in pending if trial_id is not None]
        if None in pending:
            classified[None] = FilesystemEvidence(
                "invalid", "verifier_isolation_unproven", False
            )
        if not pending_ids:
            return classified
        key: bytes | None = None
        for trial_id in pending_ids:
            observation = observations.get(trial_id)
            if observation is None:
                classified[trial_id] = FilesystemEvidence(
                    "invalid", "observation_failed", False
                )
                continue
            absence_reason = self._provider_absence_reason(observation)
            if absence_reason is not None:
                classified[trial_id] = FilesystemEvidence(
                    "invalid", absence_reason, False
                )
                continue
            try:
                resource_status = self._ops.read_bytes(
                    state_dir / f"isolation-status-{trial_id}.json"
                )
            except OSError:
                resource_status = b""
            if resource_status == _RESOURCE_REFUSAL_PAYLOAD:
                classified[trial_id] = FilesystemEvidence(
                    "invalid", "verifier_resource_bounds_exceeded", False
                )
                continue
            if key is None:
                try:
                    key = self._ops.read_bytes(state_dir / "hmac.key")
                except OSError:
                    key = b""
            if len(key) < 32:
                classified[trial_id] = FilesystemEvidence(
                    "invalid", "observation_failed", False
                )
                continue
            mutation_reason = self._artifact_mutation_reason(
                output_dir, observation, key
            )
            if mutation_reason is not None:
                classified[trial_id] = FilesystemEvidence(
                    "invalid", mutation_reason, False
                )
            else:
                # A valid END binding still lacks later trust prerequisites.
                classified[trial_id] = FilesystemEvidence(
                    "invalid", "verifier_isolation_unproven", False
                )
        return classified

    def inspect(
        self,
        output_dir: Path,
        expected_platform_job_id: UUID | None,
        trial_id: UUID | None = None,
    ) -> FilesystemEvidence:
        return self.inspect_batch(output_dir, expected_platform_job_id, (trial_id,))[
            trial_id
        ]


def _docker_compose_project_name(session_id: str) -> str:
    name = session_id.lower()
    if not re.match(r"^[a-z0-9]", name):
        name = "0" + name
    return re.sub(r"[^a-z0-9_-]", "-", name)


def _verifier_session_id(trial_name: str) -> str:
    raw = f"{trial_name}__verifier__trial"
    safe = "".join(
        character if character.isalnum() or character in "-._" else "_"
        for character in raw
    )
    if len(safe) <= _MAX_VERIFIER_ENV_SESSION_ID_LEN:
        return safe
    digest = hashlib.sha1(safe.encode()).hexdigest()[:8]
    suffix = f"__{digest}"
    prefix = safe[: _MAX_VERIFIER_ENV_SESSION_ID_LEN - len(suffix)].rstrip("-._")
    return f"{prefix}{suffix}"


def _provider_sessions(trial_name: str) -> tuple[str, str]:
    return (
        _docker_compose_project_name(f"{trial_name}__env"),
        _docker_compose_project_name(_verifier_session_id(trial_name)),
    )


def gc_plugin_state_pass(
    state_dir: Path, trial_names: Iterable[str]
) -> EvidenceCleanupResult:
    """Run one provider-gated, descriptor-relative, resumable GC pass."""

    removals = 0

    def result(
        *, complete: bool = False, provider_blocked: bool = False
    ) -> EvidenceCleanupResult:
        return EvidenceCleanupResult(
            complete=complete,
            progressed=removals > 0,
            provider_blocked=provider_blocked,
        )

    names = tuple(dict.fromkeys(trial_names))
    ops = _RealOps()
    for trial_name in names:
        agent_session, verifier_session = _provider_sessions(trial_name)
        if ops.provider_session_state(agent_session) != "absent":
            return result(provider_blocked=True)
        if ops.provider_session_state(verifier_session) != "absent":
            return result(provider_blocked=True)

    directory_flag = getattr(os, "O_DIRECTORY", 0)
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
    if not directory_flag or not nofollow_flag:
        return result()
    flags = os.O_RDONLY | directory_flag | nofollow_flag
    deadline = time.monotonic() + _GC_MAX_SECONDS

    def budget_available() -> bool:
        return removals < _GC_MAX_REMOVALS and time.monotonic() < deadline

    def remove_tree_contents(directory: int) -> bool:
        nonlocal removals
        with os.scandir(directory) as entries:
            for entry in entries:
                if not budget_available():
                    return False
                try:
                    metadata = os.stat(
                        entry.name, dir_fd=directory, follow_symlinks=False
                    )
                    if stat.S_ISDIR(metadata.st_mode):
                        child = os.open(entry.name, flags, dir_fd=directory)
                        try:
                            if not remove_tree_contents(child):
                                return False
                        finally:
                            os.close(child)
                        os.rmdir(entry.name, dir_fd=directory)
                    else:
                        os.unlink(entry.name, dir_fd=directory)
                    removals += 1
                except OSError:
                    return False
        return True

    def state_entry_names(directory: int) -> list[str] | None:
        entries_seen: list[str] = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if (
                    len(entries_seen) >= _GC_MAX_STATE_ENTRIES
                    or time.monotonic() >= deadline
                ):
                    return None
                entries_seen.append(entry.name)
        return entries_seen

    try:
        parent = os.open(state_dir.parent, flags)
    except OSError:
        return result()
    try:
        try:
            state = os.open(state_dir.name, flags, dir_fd=parent)
        except OSError:
            return result()
        try:
            metadata = os.fstat(state)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o700
            ):
                return result()
            state_names = state_entry_names(state)
            if state_names is None:
                return result()
            quarantines = [
                name for name in state_names if name.startswith(_QUARANTINE_PREFIX)
            ]
            if quarantines and not names:
                return result(provider_blocked=True)
            for name in quarantines:
                try:
                    UUID(name.removeprefix(_QUARANTINE_PREFIX))
                    quarantine = os.open(name, flags, dir_fd=state)
                except (OSError, ValueError):
                    return result()
                try:
                    if not remove_tree_contents(quarantine) or not budget_available():
                        return result()
                finally:
                    os.close(quarantine)
                try:
                    os.rmdir(name, dir_fd=state)
                except OSError:
                    return result()
                removals += 1

            remaining = state_entry_names(state)
            if remaining is None:
                return result()
            for name in remaining:
                if not budget_available():
                    return result()
                try:
                    metadata = os.stat(name, dir_fd=state, follow_symlinks=False)
                    if stat.S_ISDIR(metadata.st_mode):
                        os.rmdir(name, dir_fd=state)
                    else:
                        os.unlink(name, dir_fd=state)
                    removals += 1
                except OSError:
                    return result()
        finally:
            os.close(state)
        try:
            os.rmdir(state_dir.name, dir_fd=parent)
        except OSError:
            return result()
        removals += 1
    finally:
        os.close(parent)
    with contextlib.suppress(OSError):
        state_dir.parent.rmdir()
    return result(complete=True)


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _artifact_hmac(
    key: bytes, relative: str, identity: dict[object, object], payload: bytes
) -> str:
    framed = (
        b"ge-a1a-end-v1\0"
        + relative.encode()
        + b"\0"
        + _json_bytes(identity)
        + b"\0"
        + payload
    )
    return hmac.new(key, framed, hashlib.sha256).hexdigest()


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def inspect_completed_runs(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID | None = None,
    trial_ids: Iterable[UUID | None],
) -> dict[UUID | None, FilesystemEvidence]:
    """Classify completed scopes after reading shared platform state once."""
    return _ObservationRotationCore(_RealOps()).inspect_batch(
        Path(output_dir), expected_platform_job_id, trial_ids
    )


def inspect_completed_run(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID | None = None,
    trial_id: UUID | None = None,
) -> FilesystemEvidence:
    """Classify one completed scope without exposing a production ops selector."""
    return inspect_completed_runs(
        output_dir,
        expected_platform_job_id=expected_platform_job_id,
        trial_ids=(trial_id,),
    )[trial_id]
