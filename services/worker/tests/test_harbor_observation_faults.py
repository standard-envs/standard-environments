"""R7: observation I/O faults fail closed without requesting paid retry."""

from __future__ import annotations

import errno
import json
from collections import Counter
from pathlib import Path
from uuid import UUID

import pytest
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run

from ge_core.harbor.evidence import (
    FilesystemEvidence,
    _ObservationRotationCore,
    _RealOps,
)

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
PLATFORM_JOB_ID = UUID("11111111-2222-4333-8444-555555555555")
HARBOR_JOB_ID = UUID("66666666-7777-4888-8999-aaaaaaaaaaaa")
LAUNCH_NONCE = UUID("bbbbbbbb-cccc-4ddd-8eee-ffffffffffff")
OBSERVATION_OPERATION = "read_end_observation"


class _FaultOps(_RealOps):
    """Test-only once-consumed fault script for the private observation port."""

    def __init__(self, fault_errno: int) -> None:
        super().__init__()
        self.operation_counts: Counter[str] = Counter()
        self.consumed_counts: Counter[str] = Counter()
        self.retry_requests = 0
        self._faults = {
            OBSERVATION_OPERATION: [
                OSError(fault_errno, "scripted observation read failure")
            ]
        }

    def exists(self, path: Path) -> bool:
        self.operation_counts["exists"] += 1
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        operation = (
            OBSERVATION_OPERATION
            if path.name == "end-observation.json"
            else f"read_{path.name}"
        )
        self.operation_counts[operation] += 1
        scripted = self._faults.get(operation, [])
        if scripted:
            self.consumed_counts[operation] += 1
            raise scripted.pop(0)
        return path.read_bytes()

    def request_retry(self) -> None:
        self.retry_requests += 1

    def remaining_faults(self, operation: str) -> int:
        return len(self._faults.get(operation, ()))


def _stage_agent_complete_reference(tmp_path: Path) -> Path:
    destination = tmp_path / "agent-complete"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=PLATFORM_JOB_ID,
            harbor_job_id=HARBOR_JOB_ID,
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=LAUNCH_NONCE,
        ),
        hmac_key=bytes(range(32)),
    )

    state = destination / "platform-state"
    envelope = json.loads((state / "reference-envelope.json").read_text())
    observation = json.loads((state / "end-observation.json").read_text())
    child_exit = json.loads((state / "child-exit.json").read_text())
    assert envelope["format"] == "ge-reference-harbor-envelope-v1"
    assert observation["observations"]
    assert child_exit["terminal"] is True
    assert staged.runtime_state_path.is_file()
    assert staged.child_exit_path.is_file()
    return staged.output_dir


@pytest.mark.parametrize(
    "fault_errno",
    [
        pytest.param(errno.ENOSPC, id="enospc"),
        pytest.param(errno.EROFS, id="read-only"),
    ],
)
def test_r7_observation_read_failure_is_fixed_invalid_without_retry(
    tmp_path: Path, fault_errno: int
) -> None:
    output_dir = _stage_agent_complete_reference(tmp_path)
    ops = _FaultOps(fault_errno)

    evidence = _ObservationRotationCore(ops).inspect(output_dir, PLATFORM_JOB_ID)

    assert {
        "evidence": evidence,
        "operation_count": ops.operation_counts[OBSERVATION_OPERATION],
        "consumed_count": ops.consumed_counts[OBSERVATION_OPERATION],
        "remaining_faults": ops.remaining_faults(OBSERVATION_OPERATION),
        "retry_requests": ops.retry_requests,
    } == {
        "evidence": FilesystemEvidence(
            authority="invalid",
            reason="observation_failed",
            sidecars_allowed=False,
        ),
        "operation_count": 1,
        "consumed_count": 1,
        "remaining_faults": 0,
        "retry_requests": 0,
    }
