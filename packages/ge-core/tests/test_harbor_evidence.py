"""R4a fail-closed classification for platform-owned Harbor state."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from ge_core.harbor import evidence
from ge_core.harbor.evidence import (
    FilesystemEvidence,
    _ObservationRotationCore,
    _RealOps,
    inspect_completed_run,
    strip_reserved_fields,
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
        self.hmac_calls = 0

    def exists(self, path: Path) -> bool:
        return path.exists() or path.is_symlink()

    def read_bytes(self, path: Path) -> bytes:
        self.read_counts[path.name] = self.read_counts.get(path.name, 0) + 1
        return path.read_bytes()

    def artifact_hmac(
        self,
        key: bytes,
        relative: str,
        identity: dict[object, object],
        payload: bytes,
    ) -> str:
        self.hmac_calls += 1
        return super().artifact_hmac(key, relative, identity, payload)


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


def test_reserved_field_reader_handles_programmatic_tuple_mappings() -> None:
    assert strip_reserved_fields(
        {"kept": ({"_ge_hidden": 1, "value": "exact"},), "_ge_root": 2}
    ) == {"kept": ({"value": "exact"},)}


def test_reserved_field_reader_preserves_nonfinite_non_reserved_values() -> None:
    sanitized = strip_reserved_fields(
        {"nan": float("nan"), "positive": float("inf"), "negative": float("-inf")}
    )
    assert isinstance(sanitized, dict)
    assert math.isnan(sanitized["nan"])
    assert sanitized["positive"] == float("inf")
    assert sanitized["negative"] == float("-inf")


@pytest.fixture
def observed_artifact() -> tuple[dict[str, object], Mock]:
    """Supply an END digest and a different buffer under frozen file metadata."""
    observed = b'{"reward":1}\n'
    identity = {
        "device": 1,
        "inode": 2,
        "mode": stat.S_IFREG | 0o600,
        "links": 1,
        "size": len(observed),
        "mtime_ns": 3,
        "ctime_ns": 4,
    }
    metadata = Mock(
        spec=os.stat_result,
        st_dev=identity["device"],
        st_ino=identity["inode"],
        st_mode=identity["mode"],
        st_nlink=identity["links"],
        st_size=identity["size"],
        st_mtime_ns=identity["mtime_ns"],
        st_ctime_ns=identity["ctime_ns"],
    )
    ops = Mock(spec=_RealOps)
    ops.lstat.return_value = metadata
    ops.read_bytes.return_value = b'{"reward":2}\n'
    ops.artifact_hmac.return_value = "1" * 64
    return {
        "relative_path": "trial/verifier/reward.json",
        "identity": identity,
        "hmac_sha256": "0" * 64,
        "raw_sha256": hashlib.sha256(observed).hexdigest(),
    }, ops


def test_end_artifact_checks_bytes_before_json_parsing(
    observed_artifact: tuple[dict[str, object], Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A buffer that fails its END digest is refused before JSON or HMAC processing."""
    artifact, ops = observed_artifact
    parser = Mock(wraps=json.loads)
    monkeypatch.setattr(evidence, "json", SimpleNamespace(loads=parser))
    output = Path("output")

    reason = _ObservationRotationCore(ops)._artifact_mutation_reason(  # noqa: SLF001
        output, {"trial_name": "trial", "artifacts": [artifact]}, bytes(range(32))
    )

    assert reason == "artifact_hmac_mismatch"
    ops.read_bytes.assert_called_once_with(output / "trial/verifier/reward.json")
    parser.assert_not_called()
    ops.artifact_hmac.assert_not_called()


@pytest.mark.parametrize(
    "raw_sha256",
    [None, False, "0" * 63, "x" * 64],
    ids=["missing", "type", "length", "hex"],
)
def test_end_artifact_requires_a_valid_raw_digest(
    observed_artifact: tuple[dict[str, object], Mock], raw_sha256: object
) -> None:
    """Incomplete END records are refused before the artifact is opened."""
    artifact, ops = observed_artifact
    if raw_sha256 is None:
        del artifact["raw_sha256"]
    else:
        artifact["raw_sha256"] = raw_sha256

    reason = _ObservationRotationCore(ops)._artifact_mutation_reason(  # noqa: SLF001
        Path("output"),
        {"trial_name": "trial", "artifacts": [artifact]},
        bytes(range(32)),
    )

    assert reason == "observation_failed"
    ops.lstat.assert_not_called()
    ops.read_bytes.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'{"_ge_hidden":NaN}', id="nonfinite-reserved-json"),
        pytest.param(b'{"value":1e999}', id="overflowed-json-number"),
        pytest.param(b'{"value":1,"value":2}', id="duplicate-json-key"),
        pytest.param(
            ("[" * 2_000 + "0" + "]" * 2_000).encode(),
            id="excessive-json-depth",
        ),
    ],
)
def test_artifact_reader_contains_json_resource_failures(
    tmp_path: Path, payload: bytes
) -> None:
    output = tmp_path / "output"
    artifact = output / "trial" / "verifier" / "reward-details.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(payload)
    metadata = artifact.stat()
    identity = {
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "mode": metadata.st_mode,
        "links": metadata.st_nlink,
        "size": metadata.st_size,
        "mtime_ns": metadata.st_mtime_ns,
        "ctime_ns": metadata.st_ctime_ns,
    }
    observation: dict[str, object] = {
        "trial_name": "trial",
        "artifacts": [
            {
                "relative_path": "trial/verifier/reward-details.json",
                "identity": identity,
                "hmac_sha256": "0" * 64,
                "raw_sha256": hashlib.sha256(payload).hexdigest(),
            }
        ],
    }

    ops = _CountingOps()
    assert (
        _ObservationRotationCore(ops)._artifact_mutation_reason(  # noqa: SLF001
            output,
            observation,
            bytes(range(32)),
        )
        == "artifact_hmac_mismatch"
    )
    assert ops.hmac_calls == 0


def test_reserved_artifact_hmac_uses_sanitized_payload(tmp_path: Path) -> None:
    output = tmp_path / "output"
    artifact = output / "trial" / "verifier" / "reward-details.json"
    artifact.parent.mkdir(parents=True)
    payload = b'{"kept":1,"_ge_hidden":2}\n'
    artifact.write_bytes(payload)
    metadata = artifact.stat()
    identity: dict[object, object] = {
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "mode": metadata.st_mode,
        "links": metadata.st_nlink,
        "size": metadata.st_size,
        "mtime_ns": metadata.st_mtime_ns,
        "ctime_ns": metadata.st_ctime_ns,
    }
    key = bytes(range(32))
    raw_hmac = _RealOps().artifact_hmac(
        key,
        "trial/verifier/reward-details.json",
        identity,
        payload,
    )
    observation: dict[str, object] = {
        "trial_name": "trial",
        "artifacts": [
            {
                "relative_path": "trial/verifier/reward-details.json",
                "identity": identity,
                "hmac_sha256": raw_hmac,
                "raw_sha256": hashlib.sha256(payload).hexdigest(),
            }
        ],
    }
    ops = _CountingOps()

    assert (
        _ObservationRotationCore(ops)._artifact_mutation_reason(  # noqa: SLF001
            output,
            observation,
            key,
        )
        == "artifact_hmac_mismatch"
    )
    assert ops.hmac_calls == 1
