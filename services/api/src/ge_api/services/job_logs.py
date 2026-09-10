"""Read bounded job-level Harbor logs even when no trial was created."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobProviderPhase, JobSubmission, UserCredential
from ge_api.services.credentials import live_secrets
from ge_core.adapters.factory import load_gcp_worker_credentials
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.s3_storage import S3Storage
from ge_core.aws_batch.client import AwsClients
from ge_core.config import Settings
from ge_core.layer_manifest import decode_layer_manifest, digest_bytes
from ge_core.models.credential import CredentialRole
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import Scrubber, is_sensitive_key, scrub

logger = logging.getLogger(__name__)
MAX_LOG_BYTES = 256 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


class JobLogRead(BaseModel):
    phase: str
    path: str = "harbor.log"
    status: Literal["available", "missing", "unavailable", "too_large"]
    content: str | None = None
    truncated: bool = False


async def credential_scrubber(
    session: AsyncSession, store: SecretStore, job: JobSubmission
) -> Scrubber:
    ids = {
        bound_id for role in CredentialRole if (bound_id := job.credential_for(role))
    }
    if not job.submitted_by:
        if ids:
            raise ValueError("bound credentials have no owner")
        return Scrubber()
    materials = await live_secrets(
        session, store, user_id=job.submitted_by, include_revoked=True
    )
    for credential_id in ids:
        credential = await session.get(UserCredential, credential_id)
        if credential is None or credential.user_id != job.submitted_by:
            raise ValueError("bound credential is unavailable")
        materials.append(await store.get(credential.secret_ref))
    scrubber = Scrubber(materials)
    for material in materials:
        try:
            pending: list[tuple[str | None, object]] = [(None, json.loads(material))]
        except ValueError:
            continue
        while pending:
            key, value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.items())
            elif isinstance(value, list):
                pending.extend((key, item) for item in value)
            elif isinstance(value, str) and key and is_sensitive_key(key) and value:
                scrubber.register(value)
    return scrubber


async def retained_log(
    storage: ObjectStorage,
    digest: str,
    phase: str,
    scrub_log: Callable[[str], str] = scrub,
) -> JobLogRead:
    raw = await storage.get_prefix(digest, MAX_MANIFEST_BYTES + 1)
    if (
        len(raw) > MAX_MANIFEST_BYTES
        or await asyncio.to_thread(digest_bytes, raw) != digest
    ):
        raise ValueError("invalid output manifest")
    entries = await asyncio.to_thread(decode_layer_manifest, raw)
    entry = next(
        (e for e in entries if e.path == "harbor.log" and not e.directory), None
    )
    if entry is None or entry.digest is None:
        return JobLogRead(phase=phase, status="missing")
    data = await storage.get_prefix(entry.digest, MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        return JobLogRead(phase=phase, status="too_large")
    if await asyncio.to_thread(digest_bytes, data) != entry.digest:
        raise ValueError("invalid log digest")
    return await asyncio.to_thread(log_tail, data, phase, scrub_log)


def log_tail(data: bytes, phase: str, scrub_log: Callable[[str], str]) -> JobLogRead:
    text = scrub_log(data.decode("utf-8", errors="replace")).encode("utf-8")
    return JobLogRead(
        phase=phase,
        status="available",
        truncated=len(text) > MAX_LOG_BYTES,
        content=text[-MAX_LOG_BYTES:].decode("utf-8", errors="ignore"),
    )


async def phase_storage(
    settings: Settings, secrets: SecretStore, job: JobSubmission, phase: str
) -> GcsStorage | S3Storage:
    reference = json.loads(job.external_ref or "{}")
    if job.environment == "gcpbatch":
        estate = settings.gcpbatch
        if (
            reference.get("bucket") != estate.bucket
            or reference.get("project") != estate.project
        ):
            raise ValueError("phase storage does not match configured estate")
        if not estate.bucket or not estate.project:
            raise ValueError("GCP storage is not configured")
        from google.cloud import storage as gcs

        _, credentials = await load_gcp_worker_credentials(settings, secrets)
        client = await asyncio.to_thread(
            gcs.Client, project=estate.project, credentials=credentials
        )
        return GcsStorage(
            estate.bucket,
            project=estate.project,
            client=client,
            credentials=credentials,
        )
    if job.environment == "awsbatch":
        ref = reference.get(phase) or {}
        region = next(
            (
                r
                for r in settings.awsbatch.regions
                if r.region == ref.get("region") and r.bucket == ref.get("bucket")
            ),
            None,
        )
        if region is None:
            raise ValueError("phase storage does not match configured estate")
        client = await asyncio.to_thread(
            AwsClients(settings.awsbatch).get, "s3", region.region
        )
        return S3Storage(region.bucket, client=client, prefix=phase)
    raise ValueError("no remote phase storage for this lane")


def local_log(
    job: JobSubmission, scrub_log: Callable[[str], str] = scrub
) -> JobLogRead:
    if not job.output_dir:
        return JobLogRead(phase="execution", status="missing")
    output = Path(job.output_dir)
    path = output / "harbor.log"
    # CLI snapshots retain logs directly; local runner output is <root>/jobs/<id>.
    if not path.exists() and not path.is_symlink():
        if output.name != str(job.job_id) or output.parent.name != "jobs":
            return JobLogRead(phase="execution", status="unavailable")
        path = output.parent.parent / "harbor.log"
    if path.is_symlink():
        raise ValueError("log cannot be a symlink")
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_SOURCE_BYTES + 1)
    except FileNotFoundError:
        return JobLogRead(phase="execution", status="missing")
    if len(data) > MAX_SOURCE_BYTES:
        return JobLogRead(phase="execution", status="too_large")
    return log_tail(data, "execution", scrub_log)


async def read_job_logs(
    job: JobSubmission,
    phases: list[JobProviderPhase],
    settings: Settings,
    secrets: SecretStore,
    scrub_log: Callable[[str], str],
) -> list[JobLogRead]:
    if job.environment not in {"gcpbatch", "awsbatch"}:
        try:
            return [await asyncio.to_thread(local_log, job, scrub_log)]
        except (OSError, ValueError):
            logger.exception("Cannot read local job log job=%s", job.job_id)
            return [JobLogRead(phase="execution", status="unavailable")]
    digests = {phase.phase: phase.output_digest for phase in phases}
    try:
        reference = json.loads(job.external_ref or "{}")
        for name in ("agent", "grader"):
            record = reference.get(name)
            if isinstance(record, dict) and not digests.get(name):
                digests[name] = record.get("output_digest")
    except (ValueError, TypeError, AttributeError):
        logger.warning("Cannot decode job handle job=%s", job.job_id)
    result = []
    for phase, digest in sorted(digests.items()):
        if not digest:
            result.append(JobLogRead(phase=phase, status="missing"))
            continue
        storage = None
        try:
            storage = await phase_storage(settings, secrets, job, phase)
            result.append(await retained_log(storage, digest, phase, scrub_log))
        except Exception:
            logger.exception(
                "Cannot read retained job log job=%s phase=%s", job.job_id, phase
            )
            result.append(JobLogRead(phase=phase, status="unavailable"))
        finally:
            if storage is not None:
                await storage.close()
    return result
