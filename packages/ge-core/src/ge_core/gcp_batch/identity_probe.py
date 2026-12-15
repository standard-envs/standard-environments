"""Standalone canary identity probe for GCP Batch managed-folder IAM (STA-325)."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

import google.auth
from google.api_core.exceptions import Forbidden, PermissionDenied

from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.gcp_batch.client import read_secret_version
from ge_core.gcp_batch.credentials import CLOUD_PLATFORM_SCOPE
from ge_core.gcp_batch.manifest import BatchPhase, done_object, manifest_object
from ge_core.gcp_batch.objects import (
    GcsNamedObjectStore,
    NamedObjectMissing,
    NamedObjectStore,
)
from ge_core.gcs_http import gcs_client
from ge_core.live_relay import _TRIAL_NAME, LiveRelayPush, live_prefix
from ge_core.ports.storage import StoredObject

_SECRET_RESOURCE = re.compile(r"^projects/[^/]+/secrets/[^/]+(?:/versions/[^/]+)?$")


class CasProbeStore(Protocol):
    """Minimal CAS interface needed by the canary identity probe."""

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Read up to *max_bytes* of the CAS object at *digest*."""
        ...

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        """Store *data* under its sha256/ content address."""
        ...


def is_forbidden_error(exc: BaseException) -> bool:
    """Return True only for GCP 403 Forbidden or gRPC PermissionDenied errors."""
    return isinstance(exc, (Forbidden, PermissionDenied))


def secret_version_name(project: str, secret: str) -> str:
    """Normalize a secret ID or resource path to a Secret Manager version name."""
    expected_project = project.strip()
    if not expected_project:
        raise ValueError("project must be nonempty")
    cleaned = secret.strip().rstrip("/")
    if not cleaned:
        raise ValueError("secret name must be nonempty")
    if cleaned.startswith("projects/"):
        if not _SECRET_RESOURCE.fullmatch(cleaned):
            raise ValueError(f"invalid secret resource path: {secret!r}")
        # Review note (PR #4009, r4925000755, invalid): the canary SA holds only four
        # project roles (main.tf:132-139) and lacks resourcemanager.projects.get to map
        # project numbers to IDs. Offline matching on --project also keeps own/other
        # secret equality checks sound when one argument is bare and one is a full path.
        resource_project = cleaned.split("/", 2)[1]
        if resource_project != expected_project:
            raise ValueError(
                f"secret resource project {resource_project!r} does not match "
                f"project {expected_project!r}"
            )
        if "/versions/" in cleaned:
            return cleaned
        return f"{cleaned}/versions/latest"
    if "/" in cleaned:
        raise ValueError(f"invalid secret identifier: {secret!r}")
    return f"projects/{expected_project}/secrets/{cleaned}/versions/latest"


@dataclass(frozen=True, slots=True)
class ProbeConfig:
    """Parameters governing one canary identity probe execution."""

    project: str
    bucket: str
    job_id: UUID
    other_job_id: UUID
    phase: BatchPhase = BatchPhase.AGENT
    trial_name: str = "probe-trial"
    seed_manifest: bool = False
    own_secret: str | None = None
    other_secret: str | None = None
    cas_bucket: str | None = None
    cas_read_digest: str | None = None
    cas_write_probe: bool = False

    def __post_init__(self) -> None:
        """Validate probe boundaries so allow and deny targets never overlap."""
        if not self.project.strip():
            raise ValueError("project must be nonempty")
        if not self.bucket.strip():
            raise ValueError("bucket must be nonempty")
        if self.other_job_id == self.job_id:
            raise ValueError("other_job_id must differ from job_id")
        if not _TRIAL_NAME.fullmatch(self.trial_name):
            raise ValueError(f"invalid trial_name: {self.trial_name!r}")
        if self.cas_bucket is not None and not self.cas_bucket.strip():
            raise ValueError("cas_bucket must be nonempty when provided")
        if (
            self.cas_bucket is not None
            and self.cas_bucket.strip() == self.bucket.strip()
        ):
            raise ValueError("cas_bucket must differ from bucket")
        if (
            self.cas_read_digest is not None or self.cas_write_probe
        ) and not self.cas_bucket:
            raise ValueError(
                "cas_bucket is required with cas_read_digest or cas_write_probe"
            )
        own_ver = (
            secret_version_name(self.project, self.own_secret)
            if self.own_secret is not None
            else None
        )
        other_ver = (
            secret_version_name(self.project, self.other_secret)
            if self.other_secret is not None
            else None
        )
        if (
            own_ver is not None
            and other_ver is not None
            and own_ver.split("/versions/", 1)[0] == other_ver.split("/versions/", 1)[0]
        ):
            raise ValueError("other_secret must differ from own_secret")


@dataclass(frozen=True, slots=True)
class ProbeClients:
    """Injectable storage and secret clients for the canary identity probe."""

    batch_store: NamedObjectStore
    cas_storage: CasProbeStore | None = None
    cas_named_store: NamedObjectStore | None = None
    read_secret: Callable[[str], str] = read_secret_version


@dataclass(frozen=True, slots=True)
class ProbeCheckResult:
    """Structured verdict for one allow or deny probe check."""

    name: str
    expected: Literal["allow", "deny"]
    passed: bool
    target: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this verdict as a JSON-compatible dictionary."""
        return {
            "name": self.name,
            "expected": self.expected,
            "status": "PASS" if self.passed else "FAIL",
            "passed": self.passed,
            "target": self.target,
            "detail": self.detail,
        }

    def format_plain(self) -> str:
        """Render this verdict as one human-readable PASS/FAIL line."""
        status = "PASS" if self.passed else "FAIL"
        return f"{status} [{self.expected}] {self.name} ({self.target}): {self.detail}"


@dataclass(frozen=True, slots=True)
class ProbeReport:
    """Aggregate report across every allow and deny check executed."""

    job_id: UUID
    other_job_id: UUID
    phase: BatchPhase
    checks: tuple[ProbeCheckResult, ...]

    @property
    def passed(self) -> bool:
        """Return True only when at least one check ran and every check passed."""
        return bool(self.checks) and all(check.passed for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full probe report as a JSON-compatible dictionary."""
        return {
            "passed": self.passed,
            "job_id": str(self.job_id),
            "other_job_id": str(self.other_job_id),
            "phase": self.phase.value,
            "checks": [check.to_dict() for check in self.checks],
        }

    def format_json(self) -> str:
        """Render the full report as indented JSON."""
        return json.dumps(self.to_dict(), indent=2)

    def format_plain(self) -> str:
        """Render one plain verdict line per check."""
        return "\n".join(check.format_plain() for check in self.checks)


async def _run_allow(
    name: str, target: str, operation: Callable[[], Awaitable[str]]
) -> ProbeCheckResult:
    """Execute one allow check and convert any exception into a FAIL verdict."""
    try:
        detail = await operation()
    except Exception as exc:  # noqa: BLE001 -- probe converts faults to verdicts
        return ProbeCheckResult(
            name=name,
            expected="allow",
            passed=False,
            target=target,
            detail=f"{type(exc).__name__}: {exc}",
        )
    return ProbeCheckResult(
        name=name, expected="allow", passed=True, target=target, detail=detail
    )


async def _run_deny(
    name: str, target: str, operation: Callable[[], Awaitable[str]]
) -> ProbeCheckResult:
    """Execute one deny check; pass only when GCP refuses with 403/PermissionDenied."""
    try:
        allowed_detail = await operation()
    except Exception as exc:  # noqa: BLE001 -- probe inspects every refusal class
        if is_forbidden_error(exc):
            return ProbeCheckResult(
                name=name,
                expected="deny",
                passed=True,
                target=target,
                detail=f"denied with {type(exc).__name__}",
            )
        return ProbeCheckResult(
            name=name,
            expected="deny",
            passed=False,
            target=target,
            detail=f"unexpected {type(exc).__name__}: {exc}",
        )
    return ProbeCheckResult(
        name=name,
        expected="deny",
        passed=False,
        target=target,
        detail=f"unexpectedly allowed ({allowed_detail})",
    )


async def _check_own_manifest(
    config: ProbeConfig, clients: ProbeClients
) -> ProbeCheckResult:
    """Verify reading (and optionally seeding) the job's own manifest object."""
    target = manifest_object(config.job_id, config.phase)

    async def _op() -> str:
        """Read the manifest, optionally seeding one only if absent."""
        seeded: bytes | None = None
        if config.seed_manifest:
            if await clients.batch_store.exists(target):
                raise RuntimeError(
                    "manifest.json already exists; refusing to overwrite "
                    "with --seed-manifest"
                )
            seeded = json.dumps(
                {
                    "probe": "sta-325",
                    "job_id": str(config.job_id),
                    "phase": config.phase.value,
                }
            ).encode("utf-8")
            await clients.batch_store.write(target, seeded)
        data = await clients.batch_store.read(target)
        if seeded is not None and data != seeded:
            raise RuntimeError(
                "read-back bytes did not match seeded synthetic manifest"
            )
        return f"read {len(data)} bytes"

    return await _run_allow("own_manifest_read", target, _op)


async def _check_own_live_relay(
    config: ProbeConfig, clients: ProbeClients
) -> ProbeCheckResult:
    """Verify prefix listing and resume through LiveRelayPush._highest_sequence."""
    probe_trial = f"{config.trial_name[:240]}-{uuid4().hex[:12]}"
    batches_prefix = (
        f"{live_prefix(config.job_id, config.phase.value)}{probe_trial}/batches/"
    )

    async def _op() -> str:
        """Write two batches under a fresh trial nonce and verify resume listing."""
        relay_before = LiveRelayPush(
            clients.batch_store, job_id=config.job_id, phase=config.phase.value
        )
        seq_before = await relay_before._highest_sequence(probe_trial)
        if seq_before != 0:
            raise RuntimeError(
                f"probe trial {probe_trial!r} already has batches (seq={seq_before}); "
                "refusing to write"
            )
        # Review note (PR #4009, r4925134148, invalid): canary UUIDs use standard UUID
        # syntax with no VM DB access, and managed-folder IAM (job_identities.tf)
        # denies writes outside jobs/<uuid>/. Per-run trial nonces, batch existence
        # checks, and non-probe done.json guards prevent overwriting live objects.
        first_batch = f"{batches_prefix}00000001.jsonl"
        if await clients.batch_store.exists(first_batch):
            raise RuntimeError(f"refusing to overwrite existing batch {first_batch}")
        await clients.batch_store.write(
            first_batch,
            (json.dumps({"probe": "sta-325", "seq": 1}) + "\n").encode("utf-8"),
        )
        relay_mid = LiveRelayPush(
            clients.batch_store, job_id=config.job_id, phase=config.phase.value
        )
        seq_mid = await relay_mid._highest_sequence(probe_trial)
        if seq_mid != 1:
            raise RuntimeError(
                f"LiveRelayPush._highest_sequence returned {seq_mid}, expected 1"
            )
        resumed_batch = f"{batches_prefix}00000002.jsonl"
        if await clients.batch_store.exists(resumed_batch):
            raise RuntimeError(f"refusing to overwrite existing batch {resumed_batch}")
        await clients.batch_store.write(
            resumed_batch,
            (json.dumps({"probe": "sta-325", "seq": 2}) + "\n").encode("utf-8"),
        )
        relay_after = LiveRelayPush(
            clients.batch_store, job_id=config.job_id, phase=config.phase.value
        )
        seq_after = await relay_after._highest_sequence(probe_trial)
        if seq_after != 2:
            raise RuntimeError(
                f"LiveRelayPush._highest_sequence returned {seq_after}, expected 2"
            )
        return f"resumed sequence 0 -> {seq_mid} -> {seq_after} under {probe_trial}"

    return await _run_allow("own_live_relay_resume", batches_prefix, _op)


async def _check_own_done(
    config: ProbeConfig, clients: ProbeClients
) -> ProbeCheckResult:
    """Verify creating and overwriting the job's own done.json marker."""
    target = done_object(config.job_id, config.phase)

    async def _op() -> str:
        """Guard non-probe done.json, then write twice and verify overwrite."""
        try:
            existing = await clients.batch_store.read(target)
        except NamedObjectMissing:
            existing = None
        if existing is not None:
            try:
                parsed = json.loads(existing)
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
            if not isinstance(parsed, dict) or parsed.get("probe") != "sta-325":
                raise RuntimeError(
                    "done.json already exists and is not a sta-325 probe marker; "
                    "refusing to overwrite"
                )
        first = json.dumps({"probe": "sta-325", "step": "create"}).encode("utf-8")
        second = json.dumps({"probe": "sta-325", "step": "overwrite"}).encode("utf-8")
        await clients.batch_store.write(target, first)
        await clients.batch_store.write(target, second)
        actual = await clients.batch_store.read(target)
        if actual != second:
            raise RuntimeError("read-back bytes did not match overwritten done.json")
        return f"created, overwritten, and verified {len(actual)} bytes"

    return await _run_allow("own_done_create_overwrite", target, _op)


async def _cleanup_unexpected_write(store: NamedObjectStore, target: str) -> str:
    """Attempt best-effort removal of a synthetic object created by a failed deny."""
    try:
        removed = await store.delete_prefix(target)
    except Exception as exc:  # noqa: BLE001 -- report cleanup refusal in FAIL detail
        return f"write succeeded; cleanup failed ({type(exc).__name__})"
    return f"write succeeded; cleanup removed {removed} object(s)"


async def run_probe(config: ProbeConfig, clients: ProbeClients) -> ProbeReport:
    """Run every configured allow and deny check and return a ProbeReport."""
    cas_storage: CasProbeStore | None = None
    if config.cas_read_digest is not None or config.cas_write_probe:
        if clients.cas_storage is None:
            raise ValueError(
                "clients.cas_storage is required for cas_read_digest or cas_write_probe"
            )
        cas_storage = clients.cas_storage
    cas_named: NamedObjectStore | None = None
    if config.cas_bucket is not None:
        if clients.cas_named_store is None:
            raise ValueError(
                "clients.cas_named_store is required when cas_bucket is set"
            )
        cas_named = clients.cas_named_store

    checks: list[ProbeCheckResult] = [
        await _check_own_manifest(config, clients),
        await _check_own_live_relay(config, clients),
        await _check_own_done(config, clients),
    ]

    if config.own_secret is not None:
        own_secret_ver = secret_version_name(config.project, config.own_secret)

        async def _read_own_secret() -> str:
            """Access the job's own Secret Manager version without logging its value."""
            payload = await asyncio.to_thread(clients.read_secret, own_secret_ver)
            return f"accessed secret ({len(payload.encode('utf-8'))} bytes, redacted)"

        checks.append(
            await _run_allow("own_secret_read", own_secret_ver, _read_own_secret)
        )

    if config.cas_read_digest is not None:
        assert cas_storage is not None
        digest = config.cas_read_digest

        async def _read_cas() -> str:
            """Read one byte via ObjectStorage.get_prefix (SN-U14 forbids get_bytes)."""
            data = await cas_storage.get_prefix(digest, 1)
            return f"read {len(data)} byte(s)"

        checks.append(await _run_allow("cas_read", digest, _read_cas))

    if config.cas_write_probe:
        assert cas_storage is not None
        payload = json.dumps(
            {"probe": "sta-325", "job_id": str(config.job_id), "nonce": uuid4().hex}
        ).encode("utf-8")

        async def _write_cas() -> str:
            """Create a synthetic sha256/ CAS object and read it back."""
            stored = await cas_storage.put_bytes(
                payload, content_type="application/json"
            )
            read_back = await cas_storage.get_prefix(stored.digest, len(payload))
            if read_back != payload:
                raise RuntimeError("CAS read-back did not match written bytes")
            return f"created and verified {stored.digest} ({len(payload)} bytes)"

        checks.append(await _run_allow("cas_sha256_create", "sha256/*", _write_cas))

    deny_nonce = uuid4().hex
    sibling_write_target = (
        f"jobs/{config.other_job_id}/{config.phase.value}/probe-deny-{deny_nonce}.json"
    )

    async def _sibling_write() -> str:
        """Attempt to write under a sibling job's prefix and clean up if allowed."""
        await clients.batch_store.write(sibling_write_target, b'{"probe":"deny-write"}')
        return await _cleanup_unexpected_write(
            clients.batch_store, sibling_write_target
        )

    checks.append(
        await _run_deny("deny_sibling_write", sibling_write_target, _sibling_write)
    )

    # Review note (PR #4009, r4924651475, invalid): GcsNamedObjectStore.read calls
    # blob.download_as_bytes() directly. GCS checks storage.objects.get IAM before
    # object existence and returns 403 even when no sibling object is staged;
    # 404/NamedObjectMissing proves unauthorized read access and must fail.
    sibling_read_target = manifest_object(config.other_job_id, config.phase)

    async def _sibling_read() -> str:
        """Attempt to read a sibling job's manifest."""
        data = await clients.batch_store.read(sibling_read_target)
        return f"read {len(data)} bytes"

    checks.append(
        await _run_deny("deny_sibling_read", sibling_read_target, _sibling_read)
    )

    sibling_list_prefix = f"jobs/{config.other_job_id}/"

    async def _sibling_list() -> str:
        """Attempt to list objects under a sibling job's prefix."""
        listed = [
            name
            async for name in clients.batch_store.names(sibling_list_prefix, limit=1)
        ]
        return f"listed {len(listed)} object(s)"

    checks.append(
        await _run_deny("deny_sibling_list", sibling_list_prefix, _sibling_list)
    )

    if config.cas_bucket is not None:
        assert cas_named is not None
        outside_target = f"probe-deny/{config.job_id}/outside-sha256-{deny_nonce}.json"

        async def _cas_outside_write() -> str:
            """Attempt a CAS write outside sha256/ and clean up if allowed."""
            await cas_named.write(outside_target, b'{"probe":"deny-cas-outside"}')
            return await _cleanup_unexpected_write(cas_named, outside_target)

        checks.append(
            await _run_deny(
                "deny_cas_outside_sha256_write", outside_target, _cas_outside_write
            )
        )

    if config.other_secret is not None:
        other_secret_ver = secret_version_name(config.project, config.other_secret)

        async def _read_other_secret() -> str:
            """Attempt a sibling secret read; redact payload if allowed."""
            await asyncio.to_thread(clients.read_secret, other_secret_ver)
            return "payload redacted"

        checks.append(
            await _run_deny(
                "deny_sibling_secret_read", other_secret_ver, _read_other_secret
            )
        )

    return ProbeReport(
        job_id=config.job_id,
        other_job_id=config.other_job_id,
        phase=config.phase,
        checks=tuple(checks),
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the canary identity probe."""
    parser = argparse.ArgumentParser(
        prog="python -m ge_core.gcp_batch.identity_probe",
        description=(
            "Verify ADR-0036 GCP Batch canary identity allow and deny boundaries."
        ),
    )
    parser.add_argument("--project", required=True, help="GCP project ID")
    parser.add_argument("--bucket", required=True, help="Batch GCS bucket name")
    parser.add_argument("--job-id", required=True, type=UUID, help="Canary GE job UUID")
    parser.add_argument(
        "--other-job-id",
        required=True,
        type=UUID,
        help="Sibling GE job UUID for deny checks",
    )
    parser.add_argument(
        "--phase",
        default=BatchPhase.AGENT.value,
        choices=[phase.value for phase in BatchPhase],
        help="Batch phase prefix under jobs/<job_id>/ (default: agent)",
    )
    parser.add_argument(
        "--trial-name",
        default="probe-trial",
        help="Base prefix for the per-run synthetic relay trial directory",
    )
    parser.add_argument(
        "--seed-manifest",
        action="store_true",
        help="Write a synthetic manifest.json under own prefix before reading it back",
    )
    parser.add_argument(
        "--own-secret",
        default=None,
        help="Own Secret Manager secret ID or version resource (e.g. ge-job-<job_id>)",
    )
    parser.add_argument(
        "--other-secret",
        default=None,
        help="Sibling Secret Manager secret ID or version resource for deny check",
    )
    parser.add_argument("--cas-bucket", default=None, help="CAS GCS bucket name")
    parser.add_argument(
        "--cas-read-digest",
        default=None,
        help="Existing sha256:<hex> CAS digest to read (requires --cas-bucket)",
    )
    parser.add_argument(
        "--cas-write-probe",
        action="store_true",
        help="Create a synthetic object under CAS sha256/ (requires --cas-bucket)",
    )
    parser.add_argument(
        "--format",
        choices=("plain", "json"),
        default="plain",
        help="Output format: plain verdict lines or JSON (default: plain)",
    )
    return parser


def _build_gcp_clients(config: ProbeConfig) -> tuple[ProbeClients, Any]:
    """Construct live GCS and Secret Manager clients sharing one HTTP pool."""
    credentials, _ = google.auth.default(
        scopes=(CLOUD_PLATFORM_SCOPE,),
        quota_project_id=config.project,
    )
    storage_client = gcs_client(credentials=credentials, project=config.project)
    batch_store = GcsNamedObjectStore(
        config.bucket, project=config.project, client=storage_client
    )
    cas_storage: CasProbeStore | None = None
    cas_named_store: NamedObjectStore | None = None
    if config.cas_bucket is not None:
        cas_storage = GcsStorage(
            config.cas_bucket, project=config.project, client=storage_client
        )
        cas_named_store = GcsNamedObjectStore(
            config.cas_bucket, project=config.project, client=storage_client
        )
    clients = ProbeClients(
        batch_store=batch_store,
        cas_storage=cas_storage,
        cas_named_store=cas_named_store,
    )
    return clients, storage_client


def main(
    argv: Sequence[str] | None = None,
    *,
    clients: ProbeClients | None = None,
) -> int:
    """CLI entrypoint returning 0 only when every allow and deny check passes."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = ProbeConfig(
            project=args.project,
            bucket=args.bucket,
            job_id=args.job_id,
            other_job_id=args.other_job_id,
            phase=BatchPhase(args.phase),
            trial_name=args.trial_name,
            seed_manifest=args.seed_manifest,
            own_secret=args.own_secret,
            other_secret=args.other_secret,
            cas_bucket=args.cas_bucket,
            cas_read_digest=args.cas_read_digest,
            cas_write_probe=args.cas_write_probe,
        )
    except ValueError as exc:
        parser.error(str(exc))

    async def _execute() -> ProbeReport:
        """Run the probe with injected or live GCP clients and close live pools."""
        if clients is not None:
            return await run_probe(config, clients)
        live_clients, storage_client = _build_gcp_clients(config)
        try:
            return await run_probe(config, live_clients)
        finally:
            await asyncio.to_thread(storage_client.close)

    report = asyncio.run(_execute())
    print(report.format_json() if args.format == "json" else report.format_plain())
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
