"""Fail-closed filesystem classification for Harbor criterion evidence.

Classification is a conjunction of refusals with exactly one accepting branch.
A scope becomes ``host_attested`` only where every predicate the earlier rungs
established holds at the same moment: a runner-owned private state directory, a
validated child-exit proof and receipt, coherent Harbor/platform/output/result/
lock identity, proven agent and verifier session absence, an unmutated set of
END-observed artifacts, and a *positively declared* single-step separate Docker
topology.  Everything else -- including a topology that declares nothing the
platform can confirm -- stays on the compatibility projection or on an exact
invalid reason.  ``inspect_batch`` is the only place that decides.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import stat
import subprocess
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple, Protocol, cast
from uuid import UUID, uuid4

from ge_core.harbor.provider_liveness import docker_client_environment

#: The one topology A1a can observe: local Docker plus a single-step
#: separate verifier. Everything else stays on the compatibility path.
_SUPPORTED_ENVIRONMENT_TYPE = "docker"
_SUPPORTED_VERIFIER_MODE = "separate"


class _PinnedTrialBytes(NamedTuple):
    """The two identity-pinned trial documents a topology is classified from."""

    result: bytes | None
    lock: bytes | None


#: No document was pinned, so no topology was declared.
_NO_PINNED_BYTES = _PinnedTrialBytes(None, None)

#: `batch_attested` is granted only by `ge_core.harbor.batch_evidence`, never
#: by this module: a Batch run is a claim about a tree that came back over the
#: wire, not about a process this host watched (121).
EvidenceAuthority = Literal[
    "host_attested", "batch_attested", "legacy_unverified", "absent", "invalid"
]
EvidenceInvalidReason = Literal[
    "agent_session_absence_unproven",
    "verifier_session_absence_unproven",
    "verifier_isolation_unproven",
    "verifier_resource_bounds_exceeded",
    "observation_failed",
    "isolation_unavailable",
    "artifact_identity_mismatch",
    "artifact_hmac_mismatch",
    "result_identity_mismatch",
    "lock_identity_mismatch",
    "harbor_job_identity_mismatch",
    "platform_job_identity_mismatch",
    "output_identity_mismatch",
    "child_exit_unproven",
    "receipt_reconciliation_failed",
    "receipt_bytes_conflict",
    "receipt_temp_conflict",
    "receipt_payload_conflict",
    "receipt_state_conflict",
    "batch_handle_missing",
    "batch_phase_not_succeeded",
    "batch_output_digest_mismatch",
    "batch_shim_state_missing",
    "batch_source_trial_mismatch",
    "batch_task_digest_mismatch",
    "batch_grader_incomplete",
    "batch_regrade_agent_elsewhere",
]
EvidenceAbsentReason = Literal["trial_cancelled"]
EvidenceReason = EvidenceInvalidReason | EvidenceAbsentReason
#: Reasons that only say a phase went unproven, not that anything failed: every Docker
#: trial lacks `host_attested`'s files, and a regrade's agent ran in its source job.
UNPROVEN_EVIDENCE_REASONS: frozenset[EvidenceInvalidReason] = frozenset(
    {"verifier_isolation_unproven", "batch_regrade_agent_elsewhere"}
)
#: Review (pre-push, 2026-10-06): the other `*_unproven` reasons stay out of the set.
#: `child_exit_unproven` also covers a failed HMAC, and the session reasons fire on
#: a session seen alive, so neither is a mere absence of proof.


@dataclass(frozen=True, slots=True)
class EvidenceCleanupResult:
    """One bounded GC pass, including whether retry made useful progress."""

    complete: bool
    progressed: bool
    provider_blocked: bool = False


_REFERENCE_FORMAT = "ge-reference-harbor-envelope-v1"
_RECEIPT_FORMAT = "ge-platform-receipt-v1"
_RECEIPT_FILE = "receipt.json"
_RECEIPT_TEMP_FILE = ".receipt.json.tmp"
LOCAL_JOBS_SUBDIR = "jobs"
LOCAL_EVIDENCE_SUBDIR = "evidence"
LOCAL_HANDOFF_FILE = ".evidence-state.json"
LOCAL_HANDOFF_FORMAT = "ge-harbor-state-handoff-v1"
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
_PRODUCTION_ENVELOPE_FILES = _REFERENCE_FILES - {"child-exit.json"}
_ARTIFACT_NAMES = {"reward.json", "reward-details.json", "reward-errors.json"}
_MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
_MAX_TRIALS = 8_192
_MAX_VERIFIER_ENV_SESSION_ID_LEN = 63
_PROVIDER_PROBE_TIMEOUT_SECONDS = 10
_GC_MAX_REMOVALS = 64
_GC_MAX_SECONDS = 0.05
_GC_MAX_STATE_ENTRIES = 4 * _MAX_TRIALS + 8
_QUARANTINE_PREFIX = "verifier-quarantine-"
#: The shim's positive record that one trial's verifier scope was replaced with
#: a freshly created directory before the verifier ran. Written only on the
#: rotation success path; every failure path writes an invalid status instead.
_ROTATION_STATUS_PREFIX = "rotation-status-"
_ROTATION_FORMAT = "ge-harbor-verifier-rotation-v1"
_MAX_RESERVED_FIELD_DEPTH = 128
#: Runner-owned state files whose privacy the classifier revalidates. Both are
#: written 0600, single-link and owner-only at launch; either losing that after
#: Harbor exits means the evidence they authenticate cannot be believed.
#:
#: A file qualifies on one of two grounds: it carries a secret, or it is the
#: anchor another document's identity is checked against. ``hmac.key`` is the
#: first -- reading it forges an END observation, writing it retro-signs one.
#: ``run-binding.json`` is the second -- it pins the launch nonce the rest of
#: the state is bound to.
#:
#: ``end-observation.json``, ``child-exit.json`` and ``reference-envelope.json``
#: are deliberately outside the tuple. They carry no secret, and their integrity
#: is already pinned by digest comparison in ``_receipt_payload``, so tampering
#: with them reaches an exact reason without a mode check. A later rung adding
#: state should ask which of the two grounds a new file meets before extending
#: this tuple.
_PRIVATE_STATE_FILES = ("hmac.key", "run-binding.json")


def holds_rewards(verifier_result: object) -> bool:
    """Whether a verifier result scored anything; an empty one did not (PR 815)."""
    return isinstance(verifier_result, Mapping) and bool(verifier_result.get("rewards"))


def strip_reserved_fields(value: object) -> object:
    """Recursively remove platform-reserved keys from untrusted JSON values.

    Harbor mappings and verifier artifacts may contain arbitrary user fields, but
    ``_ge_*`` is the platform namespace.  This deep reader is the single
    sanitizer used before those values enter HMAC payloads or relational ingest.
    Non-reserved keys, sequence order, and scalar values are preserved exactly.
    Structures beyond the fixed depth bound raise ``ValueError`` rather than
    returning a partially sanitized value.
    """

    def visit(item: object, depth: int) -> object:
        if isinstance(item, (Mapping, list, tuple)):
            if depth >= _MAX_RESERVED_FIELD_DEPTH:
                raise ValueError("reserved-field structure exceeds maximum depth")
            child_depth = depth + 1
            if isinstance(item, Mapping):
                return {
                    key: visit(child, child_depth)
                    for key, child in item.items()
                    if not (isinstance(key, str) and key.startswith("_ge_"))
                }
            if isinstance(item, list):
                return [visit(child, child_depth) for child in item]
            return tuple(visit(child, child_depth) for child in item)
        return item

    return visit(value, 0)


@dataclass(frozen=True, slots=True)
class FilesystemEvidence:
    """How sidecar-derived evidence at one Harbor output root may be consumed."""

    authority: EvidenceAuthority
    reason: EvidenceReason | None
    sidecars_allowed: bool
    # Private replay token. It is produced only from a stable canonical receipt,
    # never from a Harbor mapping, and is intentionally outside value equality so
    # the public three-field classification contract remains unchanged.
    receipt_digest: str | None = field(default=None, compare=False, repr=False)
    _replay_hmac_key: bytes | None = field(default=None, compare=False, repr=False)

    @property
    def replay_protected(self) -> bool:
        return self._replay_hmac_key is not None

    def protected_payload_hmac(self, value: object) -> str | None:
        """Return an opaque identity without exposing or persisting raw bytes."""
        if self._replay_hmac_key is None:
            return None
        sanitized = strip_reserved_fields(value)
        _validate_finite_json(sanitized)
        framed = b"ge-a1a-relational-replay-v1\0" + _json_bytes(sanitized)
        return hmac.new(self._replay_hmac_key, framed, hashlib.sha256).hexdigest()


class _Ops(Protocol):
    """Private port for fallible filesystem operations used by later rungs."""

    def exists(self, path: Path) -> bool: ...

    def read_bytes(self, path: Path) -> bytes: ...

    def lstat(self, path: Path) -> os.stat_result: ...

    def artifact_hmac(
        self,
        key: bytes,
        relative: str,
        identity: dict[object, object],
        payload: bytes,
    ) -> str: ...

    def write_receipt_temp(self, path: Path, payload: bytes) -> None: ...

    def seal_receipt_temp(self, path: Path) -> None: ...

    def publish_receipt(
        self, temporary: Path, receipt: Path, state_dir: Path
    ) -> None: ...

    def unlink(self, name: str, *, dir_fd: int) -> None: ...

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

    def artifact_hmac(
        self,
        key: bytes,
        relative: str,
        identity: dict[object, object],
        payload: bytes,
    ) -> str:
        return _artifact_hmac(key, relative, identity, payload)

    def write_receipt_temp(self, path: Path, payload: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            written = 0
            while written < len(payload):
                amount = os.write(descriptor, payload[written:])
                if amount <= 0:
                    raise OSError("receipt temp write made no progress")
                written += amount
        finally:
            os.close(descriptor)

    def seal_receipt_temp(self, path: Path) -> None:
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
            ):
                raise PermissionError("receipt temp is not a private regular file")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def publish_receipt(self, temporary: Path, receipt: Path, state_dir: Path) -> None:
        # Hard-link publication gives the destination O_EXCL semantics: unlike
        # replace/rename, it can never overwrite canonical bytes installed by a
        # concurrent reconciler. The reconciler repairs the bounded two-link
        # crash state before trusting either name.
        if os.link in os.supports_follow_symlinks:
            os.link(temporary, receipt, follow_symlinks=False)
        else:  # pragma: no cover - supported on Linux/macOS production workers
            os.link(temporary, receipt)
        os.unlink(temporary)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        directory = os.open(state_dir, flags)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def unlink(self, name: str, *, dir_fd: int) -> None:
        os.unlink(name, dir_fd=dir_fd)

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
        self._shared_reads: dict[Path, bytes] = {}

    def _read_shared_bytes(self, path: Path) -> bytes:
        payload = self._shared_reads.get(path)
        if payload is None:
            payload = self._ops.read_bytes(path)
            self._shared_reads[path] = payload
        return payload

    def _read_reference_object(self, path: Path) -> dict[str, object] | None:
        try:
            value = json.loads(self._read_shared_bytes(path))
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
            or set(files) not in (_REFERENCE_FILES, _PRODUCTION_ENVELOPE_FILES)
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
            UUID(platform_value)
            UUID(harbor_value)
            UUID(nonce_value)
        except ValueError:
            return False
        return (
            binding.get("format") == _REFERENCE_FORMAT
            and files.get("run-binding.json")
            == hashlib.sha256(
                self._read_shared_bytes(state_dir / "run-binding.json")
            ).hexdigest()
            and type(binding.get("output_device")) is int
            and type(binding.get("output_inode")) is int
            and (
                binding.get("receipt_digest") is None
                or isinstance(binding.get("receipt_digest"), str)
            )
        )

    def _receipt_payload(
        self,
        state_dir: Path,
        output_dir: Path,
        expected_platform_job_id: UUID,
    ) -> tuple[bytes | None, EvidenceInvalidReason | None]:
        """Validate the independently staged exit proof and seal its durable inputs."""
        try:
            envelope_bytes = self._read_shared_bytes(
                state_dir / "reference-envelope.json"
            )
            binding_bytes = self._read_shared_bytes(state_dir / "run-binding.json")
            key = self._read_shared_bytes(state_dir / "hmac.key")
            journal_bytes = self._read_shared_bytes(state_dir / "end-observation.json")
            child_exit_bytes = self._read_shared_bytes(state_dir / "child-exit.json")
        except OSError:
            return None, "child_exit_unproven"
        try:
            envelope = json.loads(envelope_bytes)
            binding = json.loads(binding_bytes)
            child_exit = json.loads(child_exit_bytes)
        except (UnicodeError, json.JSONDecodeError):
            return None, "child_exit_unproven"
        if not all(
            isinstance(value, dict) for value in (envelope, binding, child_exit)
        ):
            return None, "child_exit_unproven"
        files = envelope.get("files")
        if envelope.get("format") != _REFERENCE_FORMAT or not isinstance(files, dict):
            return None, "child_exit_unproven"
        actual_digests = {
            "run-binding.json": hashlib.sha256(binding_bytes).hexdigest(),
            "hmac.key": hashlib.sha256(key).hexdigest(),
            "end-observation.json": hashlib.sha256(journal_bytes).hexdigest(),
            "child-exit.json": hashlib.sha256(child_exit_bytes).hexdigest(),
        }
        production_envelope = set(files) == _PRODUCTION_ENVELOPE_FILES
        manifest_digests = (
            {name: digest for name, digest in actual_digests.items() if name in files}
            if production_envelope
            else actual_digests
        )
        if files != manifest_digests or len(key) < 32:
            return None, "child_exit_unproven"

        platform_value = binding.get("platform_job_id")
        launch_nonce = binding.get("launch_nonce")
        output_device = binding.get("output_device")
        output_inode = binding.get("output_inode")
        try:
            platform_job_id = (
                UUID(platform_value) if isinstance(platform_value, str) else None
            )
            if isinstance(launch_nonce, str):
                UUID(launch_nonce)
            else:
                raise ValueError
        except ValueError:
            return None, "child_exit_unproven"

        binding_digest = actual_digests["run-binding.json"]
        journal_digest = actual_digests["end-observation.json"]
        exit_code = child_exit.get("exit_code")
        if (
            type(exit_code) is not int
            or exit_code < 0
            or child_exit.get("terminal") is not True
        ):
            # A signal-killed Harbor may not have run its scrub/finally path.
            return None, "child_exit_unproven"
        if child_exit.get("format") == _REFERENCE_FORMAT:
            if production_envelope:
                return None, "child_exit_unproven"
            unsigned = {
                "format": _REFERENCE_FORMAT,
                "binding_sha256": binding_digest,
                "journal_sha256": journal_digest,
                "launch_nonce": launch_nonce,
                "exit_code": exit_code,
                "terminal": True,
            }
            expected_hmac = hmac.new(
                key, _json_bytes(unsigned), hashlib.sha256
            ).hexdigest()
            if (
                set(child_exit) != set(unsigned) | {"hmac_sha256"}
                or not isinstance(child_exit.get("hmac_sha256"), str)
                or not hmac.compare_digest(child_exit["hmac_sha256"], expected_hmac)
            ):
                return None, "child_exit_unproven"
        elif child_exit.get("format") == "ge-harbor-child-exit-v1":
            pid = child_exit.get("pid")
            if (
                set(child_exit)
                != {
                    "format",
                    "platform_job_id",
                    "run_id",
                    "pid",
                    "pgid",
                    "start_identity",
                    "exit_code",
                    "terminal",
                }
                or child_exit.get("platform_job_id") != str(expected_platform_job_id)
                or child_exit.get("run_id") != launch_nonce
                or type(pid) is not int
                or pid <= 0
                or child_exit.get("pgid") != pid
                or not isinstance(child_exit.get("start_identity"), str)
                or not child_exit["start_identity"].strip()
            ):
                return None, "child_exit_unproven"
        else:
            return None, "child_exit_unproven"

        if platform_job_id != expected_platform_job_id:
            return None, "platform_job_identity_mismatch"
        try:
            output_identity = self._ops.lstat(output_dir)
        except OSError:
            return None, "output_identity_mismatch"
        if (
            type(output_device) is not int
            or type(output_inode) is not int
            or (output_identity.st_dev, output_identity.st_ino)
            != (output_device, output_inode)
        ):
            return None, "output_identity_mismatch"

        return (
            _json_bytes(
                {
                    "format": _RECEIPT_FORMAT,
                    "platform_job_id": str(expected_platform_job_id),
                    "launch_nonce": launch_nonce,
                    "output_device": output_device,
                    "output_inode": output_inode,
                    "binding_sha256": binding_digest,
                    "journal_sha256": journal_digest,
                    "child_exit_sha256": actual_digests["child-exit.json"],
                }
            ),
            None,
        )

    def _read_private_receipt(self, path: Path) -> bytes:
        before = self._ops.lstat(path)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size > 8 * 1024 * 1024
        ):
            raise PermissionError("receipt state is not a private regular file")
        payload = self._ops.read_bytes(path)
        after = self._ops.lstat(path)
        if (
            _stat_identity(before) != _stat_identity(after)
            or len(payload) != before.st_size
        ):
            raise OSError("receipt state changed while it was read")
        return payload

    @staticmethod
    def _read_private_receipt_at(directory: int, name: str) -> bytes:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(name, flags, dir_fd=directory)
        try:
            before = os.fstat(descriptor)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.geteuid()
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600
                or before.st_size > 8 * 1024 * 1024
            ):
                raise PermissionError("receipt state is not a private regular file")
            chunks: list[bytes] = []
            remaining = before.st_size
            while remaining:
                chunk = os.read(descriptor, min(remaining, 64 * 1024))
                if not chunk:
                    raise OSError("receipt state ended before its recorded size")
                chunks.append(chunk)
                remaining -= len(chunk)
            payload = b"".join(chunks)
            after = os.fstat(descriptor)
            if _stat_identity(before) != _stat_identity(after):
                raise OSError("receipt state changed while it was read")
            return payload
        finally:
            os.close(descriptor)

    @staticmethod
    def _receipt_document(payload: bytes) -> dict[str, object] | None:
        """Parse only the frozen canonical receipt shape, with no loose JSON forms."""
        try:
            value = json.loads(
                payload,
                object_pairs_hook=_unique_json_object,
                parse_constant=_reject_nonfinite_json,
            )
        except (UnicodeError, ValueError, json.JSONDecodeError):
            return None
        digest_fields = ("binding_sha256", "journal_sha256", "child_exit_sha256")
        if (
            not isinstance(value, dict)
            or set(value)
            != {
                "format",
                "platform_job_id",
                "launch_nonce",
                "output_device",
                "output_inode",
                *digest_fields,
            }
            or value.get("format") != _RECEIPT_FORMAT
            or not isinstance(value.get("platform_job_id"), str)
            or not isinstance(value.get("launch_nonce"), str)
            or type(value.get("output_device")) is not int
            or type(value.get("output_inode")) is not int
            or any(
                not isinstance(value.get(name), str)
                or re.fullmatch(r"[0-9a-f]{64}", cast(str, value.get(name))) is None
                for name in digest_fields
            )
        ):
            return None
        try:
            UUID(cast(str, value["platform_job_id"]))
            UUID(cast(str, value["launch_nonce"]))
        except ValueError:
            return None
        return value if payload == _json_bytes(value) else None

    @classmethod
    def _receipt_conflict_reason(
        cls, published: bytes, expected: bytes
    ) -> EvidenceInvalidReason | None:
        if published == expected:
            return None
        actual_document = cls._receipt_document(published)
        expected_document = cls._receipt_document(expected)
        if actual_document is None or expected_document is None:
            return "receipt_bytes_conflict"
        identity_fields = (
            "format",
            "platform_job_id",
            "launch_nonce",
            "output_device",
            "output_inode",
        )
        if any(
            actual_document.get(name) != expected_document.get(name)
            for name in identity_fields
        ):
            return "receipt_state_conflict"
        return "receipt_payload_conflict"

    def _recover_link_publish(self, state_dir: Path) -> bytes | None:
        """Finish the sole crash gap in no-replace hard-link publication."""
        receipt = state_dir / _RECEIPT_FILE
        temporary = state_dir / _RECEIPT_TEMP_FILE
        try:
            receipt_before = self._ops.lstat(receipt)
            temp_before = self._ops.lstat(temporary)
            if (
                not stat.S_ISREG(receipt_before.st_mode)
                or receipt_before.st_uid != os.geteuid()
                or stat.S_IMODE(receipt_before.st_mode) != 0o600
                or receipt_before.st_nlink != 2
                or _stat_identity(receipt_before) != _stat_identity(temp_before)
                or receipt_before.st_size > 8 * 1024 * 1024
            ):
                return None
            payload = self._ops.read_bytes(receipt)
            receipt_after = self._ops.lstat(receipt)
            temp_after = self._ops.lstat(temporary)
            if (
                _stat_identity(receipt_before) != _stat_identity(receipt_after)
                or _stat_identity(temp_before) != _stat_identity(temp_after)
                or len(payload) != receipt_before.st_size
            ):
                return None
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            directory = os.open(state_dir, flags)
            try:
                metadata = os.fstat(directory)
                if (
                    not stat.S_ISDIR(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o700
                ):
                    return None
                try:
                    self._ops.unlink(_RECEIPT_TEMP_FILE, dir_fd=directory)
                except FileNotFoundError:
                    # A concurrent recovery may have completed the identical
                    # two-link state after our stable read. Re-fsync and accept
                    # only the now-private canonical file.
                    os.fsync(directory)
                    return self._read_private_receipt(receipt)
                os.fsync(directory)
            finally:
                os.close(directory)
            return payload
        except OSError:
            return None

    def _settle_published_temp(
        self, state_dir: Path, payload: bytes, *, mutate: bool = True
    ) -> EvidenceInvalidReason | None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            directory = os.open(state_dir, flags)
        except OSError:
            return "receipt_reconciliation_failed"
        try:
            try:
                staged = self._read_private_receipt_at(directory, _RECEIPT_TEMP_FILE)
            except FileNotFoundError:
                return None
            except OSError:
                staged = None
            metadata = os.fstat(directory)
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o700
            ):
                return "receipt_reconciliation_failed"
            if staged == payload:
                if not mutate:
                    return None
                os.unlink(_RECEIPT_TEMP_FILE, dir_fd=directory)
            elif staged is not None:
                # Once canonical bytes exist, a different complete private temp
                # is durable conflict evidence. Leave both names untouched so a
                # retry cannot erase the conflict and later become eligible.
                return "receipt_temp_conflict"
            else:
                # Unsafe/non-regular crash debris has no candidate bytes. Keep
                # the R13 bounded quarantine behavior without treating it as an
                # alternate receipt payload. Read-only inspection never settles.
                if not mutate:
                    return "receipt_reconciliation_failed"
                rejected = f".receipt.rejected-{uuid4().hex}"
                os.rename(
                    _RECEIPT_TEMP_FILE,
                    rejected,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                )
            os.fsync(directory)
            return None
        except OSError:
            return "receipt_reconciliation_failed"
        finally:
            os.close(directory)

    def _publish_receipt(
        self, state_dir: Path, payload: bytes
    ) -> tuple[str | None, EvidenceInvalidReason | None]:
        """Converge crashes while preserving and categorizing every conflict."""
        receipt = state_dir / _RECEIPT_FILE
        temporary = state_dir / _RECEIPT_TEMP_FILE
        for _ in range(3):
            try:
                published = self._read_private_receipt(receipt)
            except FileNotFoundError:
                pass
            except OSError:
                recovered = self._recover_link_publish(state_dir)
                if recovered is None:
                    return None, "receipt_reconciliation_failed"
                digest = hashlib.sha256(recovered).hexdigest()
                conflict = self._receipt_conflict_reason(recovered, payload)
                return digest, conflict
            else:
                digest = hashlib.sha256(published).hexdigest()
                conflict = self._receipt_conflict_reason(published, payload)
                if conflict is not None:
                    return digest, conflict
                return digest, self._settle_published_temp(state_dir, payload)
            try:
                staged = self._read_private_receipt(temporary)
            except FileNotFoundError:
                try:
                    self._ops.write_receipt_temp(temporary, payload)
                except FileExistsError:
                    continue
                except OSError:
                    return None, "receipt_reconciliation_failed"
                staged = payload
            except OSError:
                return None, "receipt_reconciliation_failed"
            if staged != payload:
                # Before publication, an interrupted temp has no authority. Move
                # it aside and reconstruct only from the still-validated proof.
                rejected = state_dir / f".receipt.rejected-{uuid4().hex}"
                try:
                    os.rename(temporary, rejected)
                except OSError:
                    return None, "receipt_reconciliation_failed"
                continue
            try:
                self._ops.seal_receipt_temp(temporary)
                if receipt.exists() or receipt.is_symlink():
                    continue
                self._ops.publish_receipt(temporary, receipt, state_dir)
                return hashlib.sha256(payload).hexdigest(), None
            except (FileExistsError, FileNotFoundError):
                continue
            except OSError:
                return None, "receipt_reconciliation_failed"
        try:
            published = self._read_private_receipt(receipt)
        except OSError:
            recovered = self._recover_link_publish(state_dir)
            if recovered is None:
                return None, "receipt_reconciliation_failed"
            published = recovered
        digest = hashlib.sha256(published).hexdigest()
        conflict = self._receipt_conflict_reason(published, payload)
        if conflict is not None:
            return digest, conflict
        return digest, self._settle_published_temp(state_dir, payload)

    def _reconcile_receipt(
        self,
        state_dir: Path,
        output_dir: Path,
        expected_platform_job_id: UUID,
        *,
        settle_temp: bool,
    ) -> tuple[bytes | None, str | None, EvidenceInvalidReason | None]:
        """Anchor replay to canonical bytes before consulting mutable state."""
        receipt = state_dir / _RECEIPT_FILE
        try:
            published = self._read_private_receipt(receipt)
        except FileNotFoundError:
            published = None
        except OSError:
            published = self._recover_link_publish(state_dir) if settle_temp else None
            if published is None:
                return None, None, "receipt_reconciliation_failed"

        if published is not None:
            digest = hashlib.sha256(published).hexdigest()
            document = self._receipt_document(published)
            if document is None or document.get("platform_job_id") != str(
                expected_platform_job_id
            ):
                return published, digest, "receipt_bytes_conflict"
            temp_reason = self._settle_published_temp(
                state_dir, published, mutate=settle_temp
            )
            if temp_reason is not None:
                return published, digest, temp_reason
            expected, state_reason = self._receipt_payload(
                state_dir, output_dir, expected_platform_job_id
            )
            if state_reason is not None or expected is None:
                return published, digest, "receipt_state_conflict"
            conflict = self._receipt_conflict_reason(published, expected)
            return published, digest, conflict

        payload, reason = self._receipt_payload(
            state_dir, output_dir, expected_platform_job_id
        )
        if reason is not None:
            return None, None, reason
        assert payload is not None
        return payload, None, None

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

    def _harbor_job_identity_reason(
        self,
        state_dir: Path,
        expected_harbor_job_id: UUID | None,
        *,
        required: bool,
    ) -> EvidenceInvalidReason | None:
        binding = self._read_reference_object(state_dir / "run-binding.json")
        harbor_value = binding.get("harbor_job_id") if binding is not None else None
        try:
            bound_harbor_job_id = (
                UUID(harbor_value) if isinstance(harbor_value, str) else None
            )
        except ValueError:
            bound_harbor_job_id = None
        if expected_harbor_job_id is None:
            return "harbor_job_identity_mismatch" if required else None
        if bound_harbor_job_id != expected_harbor_job_id:
            return "harbor_job_identity_mismatch"
        return None

    def _result_lock_identity_reason(
        self, output_dir: Path, observation: dict[str, object]
    ) -> tuple[EvidenceInvalidReason | None, _PinnedTrialBytes]:
        """Pin result/lock identity and hand back both verified documents.

        The bytes are returned so topology classification reads exactly what
        END hashed rather than re-opening the paths for a second, unpinned read.
        The trial declares its scope count and resolved verifier mode in the
        result and its environment in the lock, so both are needed.
        """
        trial_name = observation.get("trial_name")
        if (
            not isinstance(trial_name, str)
            or not trial_name
            or Path(trial_name).name != trial_name
        ):
            return "observation_failed", _NO_PINNED_BYTES
        verified: dict[str, bytes | None] = {"result.json": None, "lock.json": None}
        for name, digest_field, mismatch_reason in (
            ("result.json", "result_sha256", "result_identity_mismatch"),
            ("lock.json", "lock_sha256", "lock_identity_mismatch"),
        ):
            expected_digest = observation.get(digest_field)
            if (
                not isinstance(expected_digest, str)
                or len(expected_digest) != 64
                or any(
                    character not in "0123456789abcdef" for character in expected_digest
                )
            ):
                return "observation_failed", _NO_PINNED_BYTES
            path = output_dir / trial_name / name
            try:
                before = self._ops.lstat(path)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_nlink != 1
                    or before.st_size > _MAX_ARTIFACT_BYTES
                ):
                    return cast(
                        EvidenceInvalidReason, mismatch_reason
                    ), _NO_PINNED_BYTES
                payload = self._ops.read_bytes(path)
                after = self._ops.lstat(path)
            except OSError:
                return cast(EvidenceInvalidReason, mismatch_reason), _NO_PINNED_BYTES
            if (
                _stat_identity(before) != _stat_identity(after)
                or len(payload) != before.st_size
                or not hmac.compare_digest(
                    hashlib.sha256(payload).hexdigest(), expected_digest
                )
            ):
                return cast(EvidenceInvalidReason, mismatch_reason), _NO_PINNED_BYTES
            verified[name] = payload
        return None, _PinnedTrialBytes(verified["result.json"], verified["lock.json"])

    def _observed_artifact_reason(
        self, output_dir: Path, state_dir: Path, observation: dict[str, object]
    ) -> tuple[EvidenceInvalidReason | None, bytes | None]:
        """Check one trial's END-observed artifacts against the shared key.

        Single entry point for the END artifact contract, so every classification
        that leaves admission reaches it the same way. The key read is shared and
        therefore happens once per batch.
        """
        try:
            key = self._read_shared_bytes(state_dir / "hmac.key")
        except OSError:
            key = b""
        if len(key) < 32:
            return "observation_failed", None
        return self._artifact_mutation_reason(output_dir, observation, key), key

    def _artifact_mutation_reason(
        self,
        output_dir: Path,
        observation: dict[str, object],
        key: bytes,
    ) -> EvidenceInvalidReason | None:
        """Verify END artifact bytes before authenticating sanitized JSON."""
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
            expected_digest = artifact.get("raw_sha256")
            if (
                not isinstance(relative, str)
                or not isinstance(identity, dict)
                or not isinstance(expected_hmac, str)
                or not isinstance(expected_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None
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
            if _stat_identity(before) != expected_identity:
                return "artifact_hmac_mismatch"
            try:
                payload = self._ops.read_bytes(path)
                after = self._ops.lstat(path)
            except OSError:
                return "artifact_hmac_mismatch"
            if (
                _stat_identity(before) != _stat_identity(after)
                or len(payload) != before.st_size
                or not hmac.compare_digest(
                    hashlib.sha256(payload).hexdigest(), expected_digest
                )
            ):
                return "artifact_hmac_mismatch"
            try:
                document = json.loads(
                    payload,
                    object_pairs_hook=_unique_json_object,
                    parse_constant=_reject_nonfinite_json,
                )
                sanitized = strip_reserved_fields(document)
                _validate_finite_json(sanitized)
                hmac_payload = (
                    payload if sanitized == document else _json_bytes(sanitized)
                )
            except (UnicodeError, ValueError, RecursionError):
                return "artifact_hmac_mismatch"
            actual_hmac = self._ops.artifact_hmac(key, relative, identity, hmac_payload)
            if not hmac.compare_digest(actual_hmac, expected_hmac):
                return "artifact_hmac_mismatch"
        return None

    def inspect_batch(
        self,
        output_dir: Path,
        expected_platform_job_id: UUID | None,
        trial_ids: Iterable[UUID | None],
        *,
        state_dir: Path | None = None,
        expected_harbor_job_id: UUID | None = None,
        publish_receipt: bool = False,
    ) -> dict[UUID | None, FilesystemEvidence]:
        self._shared_reads.clear()
        unique_ids = tuple(dict.fromkeys(trial_ids))
        if not unique_ids:
            return {}
        state_dir = state_dir or output_dir.parent / "platform-state"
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
                        "invalid",
                        "verifier_isolation_unproven",
                        _rotated_before_grading(state_dir, output_dir, trial_id),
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
        assert expected_platform_job_id is not None
        admissible: dict[UUID, dict[str, object]] = {}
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
            admissible[trial_id] = observation
        receipt_payload: bytes | None = None
        receipt_digest: str | None = None
        if admissible:
            receipt_payload, receipt_digest, receipt_reason = self._reconcile_receipt(
                state_dir,
                output_dir,
                expected_platform_job_id,
                settle_temp=publish_receipt,
            )
            if receipt_reason is not None:
                classified.update(
                    {
                        trial_id: FilesystemEvidence(
                            "invalid", receipt_reason, False, receipt_digest
                        )
                        for trial_id in admissible
                    }
                )
                return classified

            harbor_reason = self._harbor_job_identity_reason(
                state_dir,
                expected_harbor_job_id,
                required=publish_receipt,
            )
            if harbor_reason is not None:
                classified.update(
                    {
                        trial_id: FilesystemEvidence(
                            "invalid", harbor_reason, False, receipt_digest
                        )
                        for trial_id in admissible
                    }
                )
                return classified

        identity_refused = False
        confirmed_topology: set[UUID] = set()
        confirmed_rotation: set[UUID] = set()
        for trial_id, observation in tuple(admissible.items()):
            identity_reason, pinned = self._result_lock_identity_reason(
                output_dir, observation
            )
            if identity_reason is not None:
                identity_refused = True
                classified[trial_id] = FilesystemEvidence(
                    "invalid", identity_reason, False, receipt_digest
                )
                del admissible[trial_id]
                continue
            if _declares_unsupported_topology(pinned):
                # A1a observes one Docker-hosted separate verifier scope per
                # trial, at {trial_name}/verifier. Every other topology breaks
                # that observation: a multi-step trial writes under
                # steps/{name}/verifier, which the scope never covers; a shared
                # verifier writes from inside the agent's own environment; and a
                # non-Docker environment leaves no provider session the observer
                # can prove absent. Attesting any of them would certify bytes
                # nobody hashed, or hashed after the graded agent could reach
                # them. The compatibility projection is their permanent
                # classification, and removing them here is what keeps the
                # topologies off the branch trust activation reads.
                #
                # Leaving admission must not lose the END artifact contract.
                # Whatever END did observe for this trial is still checked
                # first: the compatibility projection claims no provenance, but
                # it is never a place a detected post-END mutation can hide.
                artifact_reason = (
                    None
                    if observation.get("artifacts") == []
                    else self._observed_artifact_reason(
                        output_dir, state_dir, observation
                    )[0]
                )
                classified[trial_id] = (
                    FilesystemEvidence("legacy_unverified", None, True)
                    if artifact_reason is None
                    else FilesystemEvidence(
                        "invalid", artifact_reason, False, receipt_digest
                    )
                )
                del admissible[trial_id]
                continue
            if _confirms_supported_topology(pinned):
                confirmed_topology.add(trial_id)
            observed_name = observation.get("trial_name")
            if isinstance(observed_name, str) and _confirms_rotation(
                state_dir, output_dir, trial_id, observed_name
            ):
                confirmed_rotation.add(trial_id)

        # A validated proof is enough to classify from; publication is what the
        # terminal caller additionally owes, so it is what that caller must
        # achieve before anything it classifies may be trusted.
        proof_confirmed = receipt_payload is not None
        if publish_receipt:
            proof_confirmed = False
            if admissible and not identity_refused:
                assert receipt_payload is not None
                published_digest, publish_reason = self._publish_receipt(
                    state_dir, receipt_payload
                )
                receipt_digest = published_digest or receipt_digest
                if publish_reason is not None:
                    classified.update(
                        {
                            trial_id: FilesystemEvidence(
                                "invalid", publish_reason, False, receipt_digest
                            )
                            for trial_id in admissible
                        }
                    )
                    return classified
                proof_confirmed = receipt_digest is not None

        # The job-scope half of the activation gate, decided once. Each term is
        # a positive confirmation of a predicate an earlier rung established --
        # never "nothing refused". `expected_harbor_job_id` is required to be
        # asserted at all, because `_harbor_job_identity_reason` deliberately
        # tolerates a caller that does not claim one on the read-only path, and
        # tolerating is not confirming. `identity_refused` is job-level: R15a
        # withholds the receipt when any scope in the batch is incoherent, and a
        # withheld receipt cannot attest its siblings either.
        job_attestable = (
            proof_confirmed
            and not identity_refused
            and expected_harbor_job_id is not None
            and _confirms_private_state(state_dir)
        )

        for trial_id, observation in admissible.items():
            mutation_reason, key = self._observed_artifact_reason(
                output_dir, state_dir, observation
            )
            if mutation_reason is not None:
                classified[trial_id] = FilesystemEvidence(
                    "invalid", mutation_reason, False, receipt_digest
                )
            elif (
                job_attestable
                and trial_id in confirmed_topology
                and trial_id in confirmed_rotation
            ):
                # The one accepting branch in this module. Reaching it means the
                # whole conjunction above held together for this scope, so the
                # END-hashed sidecars may finally be believed.
                classified[trial_id] = FilesystemEvidence(
                    "host_attested",
                    None,
                    True,
                    receipt_digest,
                    key,
                )
            else:
                # A valid END binding whose trust prerequisites are not all
                # positively confirmed stays exactly where it was before R4b.
                classified[trial_id] = FilesystemEvidence(
                    "invalid",
                    "verifier_isolation_unproven",
                    False,
                    receipt_digest,
                    key,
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
    return _gc_plugin_state_pass(state_dir, trial_names, _RealOps())


def _gc_plugin_state_pass(
    state_dir: Path, trial_names: Iterable[str], ops: _Ops
) -> EvidenceCleanupResult:
    """Private GC core sharing the same fallible-operations port as receipts."""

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
                        ops.unlink(entry.name, dir_fd=directory)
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
                        ops.unlink(name, dir_fd=state)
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


def _validate_finite_json(value: object) -> None:
    if isinstance(value, Mapping):
        for item in value.values():
            _validate_finite_json(item)
    elif isinstance(value, list):
        for item in value:
            _validate_finite_json(item)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("nonfinite JSON number is not allowed")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON object key is not allowed")
        value[key] = item
    return value


def _reject_nonfinite_json(value: str) -> None:
    del value
    raise ValueError("nonfinite JSON constant is not allowed")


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


def _pinned_document(payload: bytes | None) -> Mapping[str, object] | None:
    if payload is None:
        return None
    try:
        document = json.loads(payload)
    except (UnicodeError, ValueError, RecursionError):
        return None
    return document if isinstance(document, Mapping) else None


def _declares_unsupported_topology(pinned: _PinnedTrialBytes) -> bool:
    """Whether identity-pinned trial bytes declare a topology A1a cannot verify.

    Only a positive declaration diverts a run to the compatibility projection.
    Bytes that do not parse as an object never declare anything, so a trial whose
    result or lock is unreadable stays on the single-scope `invalid` path it
    already takes: the trusted reader drops an unparseable trial result before
    any authority is persisted, and a topology the platform cannot confirm must
    fail closed rather than be reclassified as compatible.

    Absence of a *field* is read in opposite directions in the two documents,
    because the two documents omit fields for opposite reasons:

    - In the result, `verifier_environment_mode` absent means this Harbor did not
      record a mode at all. That is not a claim about the topology, so it does
      not divert and the run stays `invalid`.
    - In the lock, a present `environment` whose `type` is absent means Harbor
      resolved the environment to an out-of-tree provider and wrote
      `import_path` instead. That *is* the declaration that this is not the
      supported provider, so it diverts. An entirely absent `environment`
      section is again no claim, and does not divert.

    Both defaults are conservative in the same direction today, because nothing
    can be trusted before R4b. They stop being equivalent the moment trust
    activates: R4b's gate must require *positive confirmation* of the supported
    topology, never merely "was not diverted here", or the two absence cases
    above become activation-eligible. `test_criterion_topology.py` pins this
    matrix so that change cannot happen silently.
    """
    result = _pinned_document(pinned.result)
    if result is not None:
        # Harbor resolves the verifier mode per step and records None at the
        # trial level exactly when it did, so a stepped trial is refused for
        # having per-step scopes rather than for an unresolved mode.
        if result.get("step_results"):
            return True
        mode = result.get("verifier_environment_mode")
        if mode is not None and mode != _SUPPORTED_VERIFIER_MODE:
            return True
    lock = _pinned_document(pinned.lock)
    if lock is not None:
        environment = lock.get("environment")
        # `type` is omitted entirely for an out-of-tree environment, which is
        # itself the declaration that this is not the supported provider.
        if (
            isinstance(environment, Mapping)
            and environment.get("type") != _SUPPORTED_ENVIRONMENT_TYPE
        ):
            return True
    return False


def _confirms_supported_topology(pinned: _PinnedTrialBytes) -> bool:
    """Whether identity-pinned trial bytes *declare* the one topology A1a verifies.

    This is the positive half of the gate `_declares_unsupported_topology` opens
    from the other side, and the two are deliberately not complements. Between
    them sits everything that declares nothing the platform can act on: a result
    that does not parse, one that omits ``step_results`` or
    ``verifier_environment_mode``, a lock that does not parse or carries no
    ``environment`` section. Before trust existed those cases were
    indistinguishable from the supported control, because both merely failed to
    divert; R6a's fail-closed matrix recorded that and said so. They are
    distinguishable here, and they must be: attesting a run whose topology was
    never declared would certify an observation whose scope nobody stated.

    All three axes are therefore read as claims that have to be present:

    - single step -- ``step_results`` is present and empty. Harbor writes the key
      on every result and leaves it null for a single-step trial, so its absence
      means this Harbor did not record scope structure at all.
    - separate verifier -- ``verifier_environment_mode`` is exactly ``separate``.
    - Docker environment -- the lock's ``environment.type`` is exactly ``docker``.
    """
    result = _pinned_document(pinned.result)
    lock = _pinned_document(pinned.lock)
    if result is None or lock is None:
        return False
    if "step_results" not in result or result["step_results"]:
        return False
    if result.get("verifier_environment_mode") != _SUPPORTED_VERIFIER_MODE:
        return False
    environment = lock.get("environment")
    return (
        isinstance(environment, Mapping)
        and environment.get("type") == _SUPPORTED_ENVIRONMENT_TYPE
    )


def _confirms_rotation(
    state_dir: Path, output_dir: Path, trial_id: UUID, trial_name: str
) -> bool:
    """Whether the shim recorded rotating *this* verifier scope, and it still matches.

    Rotation is what separates bytes the verifier wrote from bytes the graded
    agent could have written: the shim moves the pre-verifier tree to a bounded
    quarantine and installs a freshly created directory in its place before the
    verifier starts. Everything downstream -- the END hashes, the receipt, the
    criterion rows -- means nothing without it, because an output tree the agent
    had already written into hashes exactly as cleanly as one it never touched.

    Before this rung the classifier inferred rotation from the absence of a
    failure status, which is the "not diverted implies attest" shape the topology
    gate is explicitly forbidden to use. It is worse here than there: a topology
    that declares nothing is at least visible in the pinned bytes, whereas an
    unrotated scope leaves no trace at all.

    So the check is positive on both halves. The receipt must exist as an
    owner-only ``0600`` single-link regular file inside the state directory --
    the same channel, and the same privacy predicate, as every other status --
    and it must still describe the directory the reader is about to believe.
    Comparing ``(st_dev, st_ino)`` is what makes it a statement about this
    verifier scope rather than about some directory that once stood there: a
    scope swapped for another after rotation has a different inode and stops
    matching, while the artifact mutations R10a covers happen *inside* the
    directory and correctly leave this check alone to reach their exact reasons.
    """
    path = state_dir / f"{_ROTATION_STATUS_PREFIX}{trial_id}.json"
    verifier = output_dir / trial_name / "verifier"
    try:
        if not path.exists() or path.is_symlink():
            return False
        _require_private_state_file(path)
        document = json.loads(path.read_bytes())
        if verifier.is_symlink():
            return False
        identity = verifier.lstat()
    except (OSError, UnicodeError, ValueError):
        return False
    return (
        isinstance(document, Mapping)
        and document.get("format") == _ROTATION_FORMAT
        and document.get("trial_id") == str(trial_id)
        and document.get("trial_name") == trial_name
        and stat.S_ISDIR(identity.st_mode)
        and (document.get("verifier_device"), document.get("verifier_inode"))
        == (identity.st_dev, identity.st_ino)
    )


#: State files only a run with END attestation state has; no lane writes them today.
_ATTESTATION_STATE_FILES = (
    "run-binding.json",
    "reference-envelope.json",
    "end-observation.json",
)


# Review (Codex, PR 745 r2): this is the answer for a run nobody attested, and no
# lane writes attestation state. The shim writes the receipt only after it saw the
# agent's session gone, and Harbor writes each trial under its own name, so a fully
# deleted state, a relocated result or a live agent all need a hand-built tree.
def _rotated_before_grading(
    state_dir: Path, output_dir: Path, trial_id: UUID | None
) -> bool:
    """Whether the shim's receipt shows this trial's verifier folder was replaced
    before grading, for a run that never had attestation state to damage."""
    if trial_id is None:
        return False
    path = state_dir / f"{_ROTATION_STATUS_PREFIX}{trial_id}.json"
    try:
        # Damaged or partial attestation state keeps its refusal: only the END
        # hashes could say its verifier files are unchanged (Codex, PR 745).
        if any(
            (state_dir / name).exists() or (state_dir / name).is_symlink()
            for name in _ATTESTATION_STATE_FILES
        ):
            return False
        if path.is_symlink() or not path.is_file():
            return False
        _require_private_state_file(path)
        document = json.loads(path.read_bytes())
    except (OSError, UnicodeError, ValueError):
        return False
    name = document.get("trial_name") if isinstance(document, Mapping) else None
    return (
        isinstance(name, str)
        and bool(name)
        and Path(name).name == name
        and _confirms_rotation(state_dir, output_dir, trial_id, name)
    )


def _confirms_private_state(state_dir: Path) -> bool:
    """Whether the state directory and its secret-bearing files are still owner-only.

    R24a proved the runner-owned handoff must revalidate this after Harbor exits,
    and enforced it where the handoff is resolved. Trust needs the same predicate
    stated positively at the moment it decides, for two reasons. Resolution is
    only one of the ways a state directory arrives -- an already-collected output
    tree carries its state as a sibling and never passes through the handoff --
    and absence is a deliberate skip there, which is right for a reader that has
    its own exact reason for a missing file and wrong for a gate that is about to
    certify one.

    So both named files must exist and satisfy the same predicate, and the
    directory holding them must itself be a real owner-only ``0700`` directory:
    a key that is private inside a directory anyone may write is a key anyone may
    replace.
    """
    try:
        metadata = state_dir.lstat()
        if (
            state_dir.is_symlink()
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o700
        ):
            return False
        for name in _PRIVATE_STATE_FILES:
            path = state_dir / name
            if not path.exists() or path.is_symlink():
                return False
            _require_private_state_file(path)
    except (OSError, ValueError):
        return False
    return True


def _require_private_state_file(path: Path) -> None:
    """Refuse a runner-owned state file that stopped being owner-only.

    ``hmac.key`` is the whole END contract. Anything able to read it can forge
    an observation the platform would otherwise be asked to attest, and anything
    able to write it can retro-sign one. The copied shim enforces exactly this
    predicate while Harbor holds the state directory open, but nothing
    re-established it afterwards: a key that gained a second hard link, lost its
    0600 mode, or became a symlink to a world-readable copy once Harbor exited
    was still read and used as if it had been private the whole time. The run
    binding is checked the same way for the same reason -- it is what pins the
    launch nonce this state belongs to.

    Absence is a different failure and stays with the readers that need the
    file, which already have exact reasons for it.
    """
    if not path.exists() and not path.is_symlink():
        return
    metadata = path.lstat()
    if (
        path.is_symlink()
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_size == 0
    ):
        raise ValueError


def _discover_local_state(
    output_dir: Path, platform_job_id: UUID
) -> tuple[Path | None, bool]:
    """Resolve one runner-owned state directory from its fixed identity handoff."""
    job_name = str(platform_job_id)
    job_dir = output_dir.parent.parent
    if (
        output_dir.name != job_name
        or output_dir.parent.name != LOCAL_JOBS_SUBDIR
        or job_dir.name != job_name
    ):
        return None, False
    evidence = job_dir / LOCAL_EVIDENCE_SUBDIR
    handoff_path = job_dir / LOCAL_HANDOFF_FILE
    descriptor = -1
    try:
        if any(
            path.is_symlink()
            for path in (job_dir, output_dir.parent, output_dir, evidence)
        ):
            raise ValueError
        descriptor = os.open(
            handoff_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size > 4096
        ):
            raise ValueError
        payload = os.read(descriptor, before.st_size + 1)
        if len(payload) != before.st_size or _stat_identity(before) != _stat_identity(
            os.fstat(descriptor)
        ):
            raise ValueError
        value = json.loads(payload)
        keys = {
            "format",
            "platform_job_id",
            "launch_nonce",
            "state_name",
            "state_device",
            "state_inode",
        }
        state_name = value.get("state_name") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or set(value) != keys
            or value.get("format") != LOCAL_HANDOFF_FORMAT
            or value.get("platform_job_id") != job_name
            or not isinstance(value.get("launch_nonce"), str)
            or not isinstance(state_name, str)
            or re.fullmatch(r"\.harbor-state-[0-9a-f]{32}", state_name) is None
        ):
            raise ValueError
        UUID(value["launch_nonce"])
        state = evidence / state_name
        state_stat = state.lstat()
        evidence_stat = evidence.lstat()
        if (
            state.is_symlink()
            or not stat.S_ISDIR(state_stat.st_mode)
            or state_stat.st_uid != os.geteuid()
            or stat.S_IMODE(state_stat.st_mode) != 0o700
            or (state_stat.st_dev, state_stat.st_ino)
            != (value.get("state_device"), value.get("state_inode"))
            or not stat.S_ISDIR(evidence_stat.st_mode)
            or evidence_stat.st_uid != os.geteuid()
            or stat.S_IMODE(evidence_stat.st_mode) != 0o700
        ):
            raise ValueError
        for name in _PRIVATE_STATE_FILES:
            _require_private_state_file(state / name)
        binding_path = state / "run-binding.json"
        if binding_path.exists():
            binding = json.loads(binding_path.read_bytes())
            if (
                not isinstance(binding, dict)
                or binding.get("launch_nonce") != value["launch_nonce"]
            ):
                raise ValueError
        return state, True
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return None, True
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _local_state_context(
    output: Path, expected: UUID | None
) -> tuple[Path | None, bool, UUID | None]:
    candidate = expected
    if candidate is None and output.parent.name == LOCAL_JOBS_SUBDIR:
        with contextlib.suppress(ValueError):
            candidate = UUID(output.name)
    if candidate is None:
        return None, False, expected
    state, local = _discover_local_state(output, candidate)
    return state, local, candidate if local else expected


def inspect_completed_runs(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID | None = None,
    expected_harbor_job_id: UUID | None = None,
    trial_ids: Iterable[UUID | None],
) -> dict[UUID | None, FilesystemEvidence]:
    """Classify completed scopes after reading shared platform state once."""
    output = Path(output_dir)
    ids = tuple(trial_ids)
    state, local, expected = _local_state_context(output, expected_platform_job_id)
    if local and state is None:
        return {
            trial_id: FilesystemEvidence(
                "invalid", "verifier_isolation_unproven", False
            )
            for trial_id in ids
        }
    return _ObservationRotationCore(_RealOps()).inspect_batch(
        output,
        expected,
        ids,
        state_dir=state,
        expected_harbor_job_id=expected_harbor_job_id,
    )


def reconcile_completed_runs(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID,
    expected_harbor_job_id: UUID | None,
    trial_ids: Iterable[UUID | None],
) -> dict[UUID | None, FilesystemEvidence]:
    """Validate and publish once for the worker's terminal ingest transaction."""
    output = Path(output_dir)
    ids = tuple(trial_ids)
    state_dir, local, expected = _local_state_context(output, expected_platform_job_id)
    if local and state_dir is None:
        return {
            trial_id: FilesystemEvidence(
                "invalid", "verifier_isolation_unproven", False
            )
            for trial_id in ids
        }
    return _ObservationRotationCore(_RealOps()).inspect_batch(
        output,
        expected,
        ids,
        state_dir=state_dir,
        expected_harbor_job_id=expected_harbor_job_id,
        publish_receipt=True,
    )


def inspect_completed_run(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID | None = None,
    expected_harbor_job_id: UUID | None = None,
    trial_id: UUID | None = None,
) -> FilesystemEvidence:
    """Classify one completed scope without exposing a production ops selector."""
    return inspect_completed_runs(
        output_dir,
        expected_platform_job_id=expected_platform_job_id,
        expected_harbor_job_id=expected_harbor_job_id,
        trial_ids=(trial_id,),
    )[trial_id]
