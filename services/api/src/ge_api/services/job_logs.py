"""Read bounded job-level Harbor logs even when no trial was created."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from ge_api.db.tables import JobProviderPhase, JobSubmission
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.s3_storage import S3Storage
from ge_core.config import Settings
from ge_core.layer_manifest import decode_layer_manifest, digest_bytes
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub

logger = logging.getLogger(__name__)
MAX_LOG_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


class JobLogRead(BaseModel):
    phase: str
    path: str = "harbor.log"
    status: Literal["available", "missing", "unavailable"]
    content: str | None = None
    truncated: bool = False


async def retained_log(storage: ObjectStorage, digest: str, phase: str) -> JobLogRead:
    raw = await storage.get_prefix(digest, MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES or digest_bytes(raw) != digest:
        raise ValueError("invalid output manifest")
    entries = decode_layer_manifest(raw)
    entry = next(
        (e for e in entries if e.path == "harbor.log" and not e.directory), None
    )
    if entry is None or entry.digest is None:
        return JobLogRead(phase=phase, status="missing")
    data = await storage.get_prefix(entry.digest, MAX_LOG_BYTES + 1)
    truncated = len(data) > MAX_LOG_BYTES
    if not truncated and digest_bytes(data) != entry.digest:
        raise ValueError("invalid log digest")
    return JobLogRead(
        phase=phase,
        status="available",
        truncated=truncated,
        content=scrub(data[:MAX_LOG_BYTES].decode("utf-8", errors="replace")),
    )


def phase_storage(
    settings: Settings, job: JobSubmission, phase: str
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
        return GcsStorage(estate.bucket, project=estate.project)
    if job.environment == "awsbatch":
        import boto3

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
        return S3Storage(
            region.bucket, client=boto3.client("s3", region_name=region.region)
        )
    raise ValueError("no remote phase storage for this lane")


def local_log(job: JobSubmission) -> JobLogRead:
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
            data = stream.read(MAX_LOG_BYTES + 1)
    except FileNotFoundError:
        return JobLogRead(phase="execution", status="missing")
    return JobLogRead(
        phase="execution",
        status="available",
        content=scrub(data[:MAX_LOG_BYTES].decode("utf-8", errors="replace")),
        truncated=len(data) > MAX_LOG_BYTES,
    )


async def read_job_logs(
    job: JobSubmission, phases: list[JobProviderPhase], settings: Settings
) -> list[JobLogRead]:
    if job.environment not in {"gcpbatch", "awsbatch"}:
        try:
            return [await asyncio.to_thread(local_log, job)]
        except (OSError, ValueError):
            logger.exception("Cannot read local job log job=%s", job.job_id)
            return [JobLogRead(phase="execution", status="unavailable")]
    result = []
    for phase in sorted(phases, key=lambda p: p.phase):
        if not phase.output_digest:
            result.append(JobLogRead(phase=phase.phase, status="missing"))
            continue
        storage = None
        try:
            storage = await asyncio.to_thread(phase_storage, settings, job, phase.phase)
            result.append(await retained_log(storage, phase.output_digest, phase.phase))
        except Exception:
            logger.exception(
                "Cannot read retained job log job=%s phase=%s", job.job_id, phase.phase
            )
            result.append(JobLogRead(phase=phase.phase, status="unavailable"))
        finally:
            if storage is not None:
                await storage.close()
    return result
