"""Fail-closed filesystem classification for Harbor criterion evidence.

This is deliberately only the pre-activation scaffold.  It recognizes the
platform-owned reference envelope used to exercise the current terminal caller,
but it cannot publish trusted evidence.  Rotation, receipt validation, and
trust activation remain later ticket-106 rungs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

EvidenceAuthority = Literal["legacy_unverified", "invalid"]
EvidenceInvalidReason = Literal["verifier_isolation_unproven"]


@dataclass(frozen=True, slots=True)
class FilesystemEvidence:
    """How sidecar-derived evidence at one Harbor output root may be consumed."""

    authority: EvidenceAuthority
    reason: EvidenceInvalidReason | None
    sidecars_allowed: bool


class _Ops(Protocol):
    """Private port for fallible filesystem operations used by later rungs."""

    def exists(self, path: Path) -> bool: ...


class _RealOps:
    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()


class _ObservationRotationCore:
    """Non-publishing core onto which observation and rotation are serialized."""

    def __init__(self, ops: _Ops) -> None:
        self._ops = ops

    def inspect(
        self, output_dir: Path, expected_platform_job_id: UUID | None
    ) -> FilesystemEvidence:
        state_dir = output_dir.parent / "platform-state"
        if not self._ops.exists(state_dir):
            return FilesystemEvidence("legacy_unverified", None, True)

        # Any platform-state presence claims the platform-controlled lifecycle.
        # Missing, malformed, mismatched, and not-yet-validated state must not
        # downgrade to the compatibility path merely because it cannot parse.
        # Merely having an END/exit envelope does not prove that the verifier
        # directory was rotated away from the agent before verification.  R4a
        # therefore consumes only Harbor's numeric aggregate and cannot publish.
        return FilesystemEvidence("invalid", "verifier_isolation_unproven", False)


def inspect_completed_run(
    output_dir: Path | str, *, expected_platform_job_id: UUID | None = None
) -> FilesystemEvidence:
    """Classify a completed output root without exposing a production ops selector."""
    return _ObservationRotationCore(_RealOps()).inspect(
        Path(output_dir), expected_platform_job_id
    )
