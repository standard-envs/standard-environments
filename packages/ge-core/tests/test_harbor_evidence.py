"""R4a fail-closed classification for platform-owned Harbor state."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from ge_core.harbor.evidence import (
    FilesystemEvidence,
    _ObservationRotationCore,
    _RealOps,
    inspect_completed_run,
)

FORMAT = "ge-reference-harbor-envelope-v1"
PLATFORM_JOB_ID = UUID("11111111-2222-4333-8444-555555555555")
OTHER_JOB_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


class _CountingOps(_RealOps):
    def __init__(self) -> None:
        super().__init__()
        self.read_counts: dict[str, int] = {}

    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        self.read_counts[path.name] = self.read_counts.get(path.name, 0) + 1
        return path.read_bytes()


@pytest.mark.parametrize(
    "state_variant",
    [
        "empty",
        "missing_binding",
        "missing_envelope",
        "malformed",
        "wrong_format",
        "platform_job_mismatch",
    ],
)
def test_platform_state_is_invalid_until_isolation_is_proven(
    tmp_path: Path, state_variant: str
) -> None:
    output = tmp_path / "output"
    output.mkdir()
    state = tmp_path / "platform-state"
    state.mkdir()
    envelope = state / "reference-envelope.json"
    binding = state / "run-binding.json"

    if state_variant == "missing_binding":
        _write_json(envelope, {"format": FORMAT})
    elif state_variant == "missing_envelope":
        _write_json(
            binding,
            {"format": FORMAT, "platform_job_id": str(PLATFORM_JOB_ID)},
        )
    elif state_variant == "malformed":
        envelope.write_text("{", encoding="utf-8")
        binding.write_text("{", encoding="utf-8")
    elif state_variant == "wrong_format":
        _write_json(envelope, {"format": "not-platform-state"})
        _write_json(
            binding,
            {
                "format": "not-platform-state",
                "platform_job_id": str(PLATFORM_JOB_ID),
            },
        )
    elif state_variant == "platform_job_mismatch":
        _write_json(
            envelope,
            {
                "format": FORMAT,
                "files": {
                    name: "0" * 64
                    for name in (
                        "run-binding.json",
                        "hmac.key",
                        "end-observation.json",
                        "child-exit.json",
                    )
                },
            },
        )
        _write_json(
            binding,
            {
                "format": FORMAT,
                "platform_job_id": str(OTHER_JOB_ID),
                "harbor_job_id": "66666666-7777-4888-8999-aaaaaaaaaaaa",
                "output_device": output.stat().st_dev,
                "output_inode": output.stat().st_ino,
                "launch_nonce": "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
                "receipt_digest": None,
            },
        )

    expected = FilesystemEvidence(
        authority="invalid",
        reason="verifier_isolation_unproven",
        sidecars_allowed=False,
    )
    assert (
        inspect_completed_run(output, expected_platform_job_id=PLATFORM_JOB_ID)
        == expected
    )

    ops = _CountingOps()
    assert _ObservationRotationCore(ops).inspect(output, PLATFORM_JOB_ID) == expected
    assert ops.read_counts.get("end-observation.json", 0) == 0


def test_only_absent_platform_state_is_legacy(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()

    assert inspect_completed_run(
        output, expected_platform_job_id=PLATFORM_JOB_ID
    ) == FilesystemEvidence(
        authority="legacy_unverified",
        reason=None,
        sidecars_allowed=True,
    )


def test_isolation_unavailable_reason_is_explicitly_fail_closed() -> None:
    assert FilesystemEvidence(
        authority="invalid",
        reason="isolation_unavailable",
        sidecars_allowed=False,
    ) == FilesystemEvidence("invalid", "isolation_unavailable", False)
