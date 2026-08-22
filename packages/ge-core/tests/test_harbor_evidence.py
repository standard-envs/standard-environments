"""R4a fail-closed classification for platform-owned Harbor state."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from ge_core.harbor.evidence import FilesystemEvidence, inspect_completed_run

FORMAT = "ge-reference-harbor-envelope-v1"
PLATFORM_JOB_ID = UUID("11111111-2222-4333-8444-555555555555")
OTHER_JOB_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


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
        _write_json(envelope, {"format": FORMAT})
        _write_json(
            binding,
            {"format": FORMAT, "platform_job_id": str(OTHER_JOB_ID)},
        )

    assert inspect_completed_run(
        output, expected_platform_job_id=PLATFORM_JOB_ID
    ) == FilesystemEvidence(
        authority="invalid",
        reason="verifier_isolation_unproven",
        sidecars_allowed=False,
    )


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
