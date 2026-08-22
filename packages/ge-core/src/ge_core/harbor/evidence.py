"""Fail-closed filesystem classification for Harbor criterion evidence.

This is deliberately only the pre-activation scaffold.  It recognizes the
platform-owned reference envelope used to exercise the current terminal caller,
but it cannot publish trusted evidence.  Rotation, receipt validation, and
trust activation remain later ticket-106 rungs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

EvidenceAuthority = Literal["legacy_unverified", "absent", "invalid"]
EvidenceInvalidReason = Literal[
    "verifier_isolation_unproven",
    "observation_failed",
    "isolation_unavailable",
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


class _RealOps:
    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        return path.read_bytes()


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
            try:
                self._ops.read_bytes(state_dir / "end-observation.json")
            except OSError:
                return FilesystemEvidence("invalid", "observation_failed", False)

        # Merely having an END/exit envelope does not prove that the verifier
        # directory was rotated away from the agent before verification.  R4a
        # therefore consumes only Harbor's numeric aggregate and cannot publish.
        return FilesystemEvidence("invalid", "verifier_isolation_unproven", False)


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
