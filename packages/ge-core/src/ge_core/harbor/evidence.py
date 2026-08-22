"""Fail-closed filesystem classification for Harbor criterion evidence.

This is deliberately only the pre-activation scaffold.  It recognizes the
platform-owned reference envelope used to exercise the current terminal caller,
but it cannot publish trusted evidence.  Rotation, receipt validation, and
trust activation remain later ticket-106 rungs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast
from uuid import UUID

EvidenceAuthority = Literal["legacy_unverified", "absent", "invalid"]
EvidenceInvalidReason = Literal[
    "verifier_isolation_unproven",
    "observation_failed",
    "isolation_unavailable",
    "artifact_identity_mismatch",
    "artifact_hmac_mismatch",
]
EvidenceAbsentReason = Literal["trial_cancelled"]
EvidenceReason = EvidenceInvalidReason | EvidenceAbsentReason

_REFERENCE_FORMAT = "ge-reference-harbor-envelope-v1"
_CANCELLATION_PAYLOAD = b'{"authority":"absent","reason":"trial_cancelled"}\n'
_REFERENCE_FILES = {
    "run-binding.json",
    "hmac.key",
    "end-observation.json",
    "child-exit.json",
}
_ARTIFACT_NAMES = {"reward.json", "reward-details.json", "reward-errors.json"}
_MAX_ARTIFACT_BYTES = 8 * 1024 * 1024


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


class _RealOps:
    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        return path.read_bytes()

    def lstat(self, path: Path) -> os.stat_result:
        return path.lstat()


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

    def _artifact_mutation_reason(
        self,
        output_dir: Path,
        trial_id: UUID,
        journal: dict[str, object],
        key: bytes,
    ) -> EvidenceInvalidReason | None:
        observations = journal.get("observations")
        if journal.get("format") != _REFERENCE_FORMAT or not isinstance(
            observations, list
        ):
            return "observation_failed"
        observation = next(
            (
                item
                for item in observations
                if isinstance(item, dict) and item.get("trial_id") == str(trial_id)
            ),
            None,
        )
        if observation is None:
            return "observation_failed"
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

    def inspect(
        self,
        output_dir: Path,
        expected_platform_job_id: UUID | None,
        trial_id: UUID | None = None,
    ) -> FilesystemEvidence:
        state_dir = output_dir.parent / "platform-state"
        if not self._ops.exists(state_dir):
            return FilesystemEvidence("legacy_unverified", None, True)

        if trial_id is not None:
            cancellation_path = state_dir / f"cancellation-status-{trial_id}.json"
            try:
                cancellation = self._ops.read_bytes(cancellation_path)
            except OSError:
                pass
            else:
                if cancellation == _CANCELLATION_PAYLOAD:
                    return FilesystemEvidence("absent", "trial_cancelled", False)

        # Any platform-state presence claims the platform-controlled lifecycle.
        # Missing, malformed, mismatched, and not-yet-validated state must not
        # downgrade to the compatibility path merely because it cannot parse.
        if self._has_agent_complete_precondition(state_dir, expected_platform_job_id):
            journal = self._read_reference_object(state_dir / "end-observation.json")
            if journal is None:
                return FilesystemEvidence("invalid", "observation_failed", False)
            if trial_id is not None:
                try:
                    key = self._ops.read_bytes(state_dir / "hmac.key")
                except OSError:
                    return FilesystemEvidence("invalid", "observation_failed", False)
                if len(key) < 32:
                    return FilesystemEvidence("invalid", "observation_failed", False)
                mutation_reason = self._artifact_mutation_reason(
                    output_dir, trial_id, journal, key
                )
                if mutation_reason is not None:
                    return FilesystemEvidence("invalid", mutation_reason, False)

        # Merely having an END/exit envelope does not prove that the verifier
        # directory was rotated away from the agent before verification.  R4a
        # therefore consumes only Harbor's numeric aggregate and cannot publish.
        return FilesystemEvidence("invalid", "verifier_isolation_unproven", False)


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


def inspect_completed_run(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID | None = None,
    trial_id: UUID | None = None,
) -> FilesystemEvidence:
    """Classify one completed scope without exposing a production ops selector."""
    return _ObservationRotationCore(_RealOps()).inspect(
        Path(output_dir), expected_platform_job_id, trial_id
    )
