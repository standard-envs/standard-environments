"""Independent reference envelope for ticket-106 consumer tests.

This module intentionally imports no ``ge_core`` or production reconciliation
code.  Its format and HMAC input are frozen test data so a production reader
cannot make its own malformed envelope self-consistent in tests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

FORMAT = "ge-reference-harbor-envelope-v1"
ROTATION_FORMAT = "ge-harbor-verifier-rotation-v1"
ALLOWLIST = ("reward.json", "reward-details.json", "reward-errors.json")


@dataclass(frozen=True)
class ReferenceRunBinding:
    platform_job_id: UUID
    harbor_job_id: UUID
    output_device: int
    output_inode: int
    launch_nonce: UUID
    receipt_digest: str | None = None


@dataclass(frozen=True)
class ReferencePlatformHarborRun:
    platform_job_id: UUID
    output_dir: Path
    runtime_state_path: Path
    child_exit_path: Path


def stage_reference_run(
    *,
    capture: Path,
    destination: Path,
    binding: ReferenceRunBinding,
    hmac_key: bytes,
    rotated_verifier: bool = True,
) -> ReferencePlatformHarborRun:
    """Copy immutable Harbor bytes and add an independently serialized envelope.

    ``rotated_verifier`` stages the shim's positive rotation record for every
    trial whose observed scope exists, which is what a real launched run leaves
    behind after the verifier directory has been replaced with a freshly created
    one. Pass ``False`` to stage a capture whose verifier directory the graded
    agent could still have written into -- an unrotated scope -- which is a
    genuinely different platform state and not merely a missing file.
    """
    if len(hmac_key) < 32:
        raise ValueError("reference HMAC key must contain at least 32 bytes")
    output = destination / "output"
    state = destination / "platform-state"
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError("destination/output must be a pre-created empty directory")
    identity = output.stat()
    if (binding.output_device, binding.output_inode) != (
        identity.st_dev,
        identity.st_ino,
    ):
        raise ValueError("binding does not identify destination/output")
    if state.exists():
        raise ValueError("platform-state already exists")

    _copy_tree_without_links(capture, output)
    state.mkdir(mode=0o700)
    os.chmod(state, 0o700)

    binding_payload = {
        "format": FORMAT,
        "platform_job_id": str(binding.platform_job_id),
        "harbor_job_id": str(binding.harbor_job_id),
        "output_device": binding.output_device,
        "output_inode": binding.output_inode,
        "launch_nonce": str(binding.launch_nonce),
        "receipt_digest": binding.receipt_digest,
    }
    binding_path = state / "run-binding.json"
    _write_private(binding_path, _json_bytes(binding_payload))
    key_path = state / "hmac.key"
    _write_private(key_path, hmac_key)

    if rotated_verifier:
        _write_rotation_records(output, state)
    observations = _observations(output, hmac_key)
    journal_payload = {
        "format": FORMAT,
        "binding_sha256": _sha256(binding_path),
        "observations": observations,
    }
    journal_path = state / "end-observation.json"
    _write_private(journal_path, _json_bytes(journal_payload))

    exit_unsigned = {
        "format": FORMAT,
        "binding_sha256": _sha256(binding_path),
        "journal_sha256": _sha256(journal_path),
        "launch_nonce": str(binding.launch_nonce),
        "exit_code": 0,
        "terminal": True,
    }
    exit_payload = dict(exit_unsigned)
    exit_payload["hmac_sha256"] = hmac.new(
        hmac_key, _json_bytes(exit_unsigned), hashlib.sha256
    ).hexdigest()
    child_exit = state / "child-exit.json"
    _write_private(child_exit, _json_bytes(exit_payload))

    envelope = {
        "format": FORMAT,
        "files": {
            path.name: _sha256(path)
            for path in (binding_path, key_path, journal_path, child_exit)
        },
    }
    _write_private(state / "reference-envelope.json", _json_bytes(envelope))
    return ReferencePlatformHarborRun(
        platform_job_id=binding.platform_job_id,
        output_dir=output,
        runtime_state_path=binding_path,
        child_exit_path=child_exit,
    )


def hmac_test_vector() -> dict[str, str]:
    """Fixed vector validating the frozen byte framing independently of filesystems."""
    key = bytes(range(32))
    relative = "trial/verifier/reward.json"
    identity = {
        "device": 11,
        "inode": 22,
        "mode": 33152,
        "links": 1,
        "size": 15,
        "mtime_ns": 33,
        "ctime_ns": 44,
    }
    payload = b'{"quality":1}\n'
    return {
        "key_hex": key.hex(),
        "relative_path": relative,
        "identity_json": _json_bytes(identity).decode().rstrip("\n"),
        "payload_hex": payload.hex(),
        "hmac_sha256": _artifact_hmac(key, relative, identity, payload),
    }


def _write_rotation_records(output: Path, state: Path) -> None:
    """Stage what the shim writes when it rotates one trial's verifier scope.

    The record names the device and inode of the directory standing at the
    observed scope, because that is what the reader compares against later. A
    trial with no root ``verifier`` directory -- a multi-step trial, whose scopes
    live under ``steps/`` -- gets no record, which is correct: there is no
    observed scope to have rotated.
    """
    result = json.loads((output / "result.json").read_text())
    trials = result.get("trial_results", [])
    if not trials:
        trials = [
            json.loads(path.read_text())
            for path in sorted(output.glob("*/result.json"))
        ]
    for trial in trials:
        trial_name = trial["trial_name"]
        verifier = output / trial_name / "verifier"
        if not verifier.is_dir() or verifier.is_symlink():
            continue
        identity = verifier.stat()
        _write_private(
            state / f"rotation-status-{trial['id']}.json",
            _json_bytes(
                {
                    "format": ROTATION_FORMAT,
                    "trial_id": str(trial["id"]),
                    "trial_name": trial_name,
                    "quarantine_name": f"verifier-quarantine-{trial['id']}",
                    "verifier_device": identity.st_dev,
                    "verifier_inode": identity.st_ino,
                }
            ),
        )


def _observations(output: Path, key: bytes) -> list[dict[str, Any]]:
    result = json.loads((output / "result.json").read_text())
    trials = result.get("trial_results", [])
    if not trials:
        trials = [
            json.loads(path.read_text())
            for path in sorted(output.glob("*/result.json"))
        ]
    rows: list[dict[str, Any]] = []
    for trial in trials:
        trial_name = trial["trial_name"]
        verifier = output / trial_name / "verifier"
        artifacts: list[dict[str, Any]] = []
        for name in ALLOWLIST:
            path = verifier / name
            if not path.exists():
                continue
            file_stat = path.lstat()
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
                raise ValueError(f"capture artifact is not a single-link file: {path}")
            relative = path.relative_to(output).as_posix()
            identity = _identity(file_stat)
            payload = path.read_bytes()
            artifacts.append(
                {
                    "relative_path": relative,
                    "identity": identity,
                    "hmac_sha256": _artifact_hmac(key, relative, identity, payload),
                    "raw_sha256": hashlib.sha256(payload).hexdigest(),
                }
            )
        rows.append(
            {
                "trial_id": trial["id"],
                "trial_name": trial_name,
                "scope": {"ordinal": None, "step_name": None},
                "result_sha256": _sha256(output / trial_name / "result.json"),
                "lock_sha256": _sha256(output / trial_name / "lock.json"),
                "artifacts": artifacts,
            }
        )
    return rows


def _artifact_hmac(
    key: bytes, relative: str, identity: dict[str, int], payload: bytes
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


def _identity(value: os.stat_result) -> dict[str, int]:
    return {
        "device": value.st_dev,
        "inode": value.st_ino,
        "mode": value.st_mode,
        "links": value.st_nlink,
        "size": value.st_size,
        "mtime_ns": value.st_mtime_ns,
        "ctime_ns": value.st_ctime_ns,
    }


def _copy_tree_without_links(source: Path, destination: Path) -> None:
    for child in sorted(source.iterdir(), key=lambda item: item.name):
        if child.is_symlink():
            raise ValueError(f"capture contains a symbolic link: {child}")
        target = destination / child.name
        if child.is_dir():
            target.mkdir()
            _copy_tree_without_links(child, target)
        elif child.is_file():
            shutil.copyfile(child, target)
        else:
            raise ValueError(f"capture contains a special file: {child}")


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _write_private(path: Path, payload: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
