"""Read bounded job-level Harbor logs even when no trial was created."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobProviderPhase, JobSubmission, UserCredential
from ge_api.services.credentials import live_secrets
from ge_api.services.job_log_redaction import load_job_log_redaction_materials
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    LOCAL_SHIP_LANES,
    LOCAL_SHIP_PHASE,
    REMOTE_PHASE_LANES,
    LaneOutputStorage,
    LaneOutputUnavailable,
    LiveRelayStore,
    phase_output_digests,
)
from ge_api.services.task_workspace import _await_without_cancelling
from ge_core.adapters.factory import build_object_storage, load_gcp_worker_credentials
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.adapters.s3_storage import S3Storage
from ge_core.aws_batch.client import AwsClients
from ge_core.aws_batch.objects import S3NamedObjectStore
from ge_core.config import Settings
from ge_core.gcp_batch.objects import GcsNamedObjectStore, NamedObjectStore
from ge_core.layer_manifest import decode_layer_manifest, digest_bytes
from ge_core.live_relay import LOG_TAIL_BYTES, LiveRelayReader, complete_lines
from ge_core.models.credential import CredentialKind, CredentialRole
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import Scrubber, has_credential_shape, is_sensitive_key, scrub

logger = logging.getLogger(__name__)
MAX_LOG_BYTES = 256 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_LOG_FILES = 128
_DIAGNOSTIC_FILES = frozenset({"harbor.log", "job.log", "trial.log", "exception.txt"})


class JobLogRead(BaseModel):
    phase: str
    path: str = "harbor.log"
    status: Literal[
        "available", "missing", "unavailable", "too_large", "withheld", "pending"
    ]
    content: str | None = None
    truncated: bool = False
    streaming: bool = False  # read while the job runs; it will grow (414)


class LogPreviewWithheld(Exception):
    pass


class LogReadBusy(Exception):
    pass


class LogReadAdmission:
    """Bound heavy requests and principal bookkeeping within this API process."""

    def __init__(self) -> None:
        self.active: set[str] = set()
        self.started: OrderedDict[str, float] = OrderedDict()

    async def run[T](
        self, principal: str, read: Callable[[], Coroutine[Any, Any, T]]
    ) -> T:
        now = time.monotonic()
        if len(self.active) >= 2 or principal in self.active:
            raise LogReadBusy()
        if now - self.started.get(principal, float("-inf")) < 2:
            raise LogReadBusy()
        self.started.pop(principal, None)
        self.started[principal] = now
        while len(self.started) > 1024:
            self.started.popitem(last=False)
        self.active.add(principal)
        try:
            return await _await_without_cancelling(asyncio.create_task(read()))
        finally:
            self.active.remove(principal)


LOG_READS = LogReadAdmission()
_LOG_CACHE: OrderedDict[tuple[str, ...], JobLogRead] = OrderedDict()


def cache_log(key: tuple[str, ...], value: JobLogRead) -> None:
    _LOG_CACHE.pop(key, None)
    _LOG_CACHE[key] = value
    while len(_LOG_CACHE) > 16:
        _LOG_CACHE.popitem(last=False)


async def credential_scrubber(
    session: AsyncSession, store: SecretStore, job: JobSubmission
) -> tuple[Scrubber, str]:
    captured = await load_job_log_redaction_materials(session, store, job.job_id)
    by_pattern = job.log_redaction_by_pattern
    if captured is not None and not by_pattern:
        return scrubber_for_materials(captured)
    ids = {
        bound_id for role in CredentialRole if (bound_id := job.credential_for(role))
    }
    materials = list(captured or [])
    if job.gateway_route is not None:
        if job.gateway_route.job_id != job.job_id:
            raise ValueError("gateway route does not belong to this job")
        materials.extend(
            await _vault_material(store, job.gateway_route.secret_ref, by_pattern)
        )
    if not job.submitted_by:
        if ids:
            raise ValueError("bound credentials have no owner")
        return Scrubber(materials), digest_bytes(json.dumps(materials).encode())
    for credential_id in ids:
        credential = await session.get(UserCredential, credential_id)
        if credential is None or credential.user_id != job.submitted_by:
            raise ValueError("bound credential is unavailable")
        # A run keeping no copy is scrubbed by patterns plus the current blob.
        if credential.kind is CredentialKind.OAUTH_SUBSCRIPTION and not by_pattern:
            raise LogPreviewWithheld()
        # Revoking deletes the blob, so a key with no known shape could not be masked.
        if by_pattern and credential.revoked_at is not None:
            raise LogPreviewWithheld()
        materials.extend(
            await _vault_material(store, credential.secret_ref, by_pattern)
        )
    materials.extend(
        await live_secrets(
            session, store, user_id=job.submitted_by, include_revoked=True
        )
    )
    return scrubber_for_materials(materials)


async def _vault_material(
    store: SecretStore, secret_ref: str, best_effort: bool
) -> list[str]:
    """The material behind `secret_ref`; a missing one refuses the read unless
    the run is scrubbed by pattern, where it is simply not masked by value."""
    try:
        return [await store.get(secret_ref)]
    except SecretNotFound:
        if best_effort:
            return []
        raise


def scrubber_for_materials(materials: list[str]) -> tuple[Scrubber, str]:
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
            elif (
                isinstance(value, str)
                and key
                and is_sensitive_key(key)
                and has_credential_shape(value)
            ):
                scrubber.register(value)
    fingerprint = digest_bytes(json.dumps(sorted(set(materials))).encode())
    return scrubber, fingerprint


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
    selected = sorted(
        (
            entry
            for entry in entries
            if not entry.directory and Path(entry.path).name in _DIAGNOSTIC_FILES
        ),
        key=lambda entry: (entry.path != "harbor.log", entry.path),
    )
    if not selected:
        return JobLogRead(phase=phase, status="missing")
    omitted = len(selected) > MAX_LOG_FILES
    if omitted:
        roots = [entry for entry in selected if entry.path == "harbor.log"]
        selected = roots or selected[:MAX_LOG_FILES]
    chunks: list[tuple[str, bytes]] = []
    remaining = MAX_SOURCE_BYTES
    for entry in selected:
        if entry.digest is None:
            raise ValueError("log entry has no digest")
        data = await storage.get_prefix(entry.digest, remaining + 1)
        if len(data) > remaining:
            return JobLogRead(phase=phase, status="too_large")
        if await asyncio.to_thread(digest_bytes, data) != entry.digest:
            raise ValueError("invalid log digest")
        chunks.append((entry.path, data))
        remaining -= len(data)
    result = await asyncio.to_thread(combined_log, chunks, phase, scrub_log)
    return result.model_copy(update={"truncated": result.truncated or omitted})


def combined_log(
    chunks: list[tuple[str, bytes]], phase: str, scrub_log: Callable[[str], str]
) -> JobLogRead:
    if len(chunks) == 1 and chunks[0][0] == "harbor.log":
        return log_tail(chunks[0][1], phase, scrub_log)
    combined = b"\n\n".join(
        f"--- {path} ---\n".encode() + data for path, data in chunks
    )
    return log_tail(combined, phase, scrub_log)


def log_tail(data: bytes, phase: str, scrub_log: Callable[[str], str]) -> JobLogRead:
    text = scrub_log(data.decode("utf-8", errors="replace")).encode("utf-8")
    return JobLogRead(
        phase=phase,
        status="available",
        truncated=len(text) > MAX_LOG_BYTES,
        content=text[-MAX_LOG_BYTES:].decode("utf-8", errors="ignore"),
    )


@dataclass(frozen=True, slots=True)
class _PhaseBucket:
    """One phase's bucket in the configured estate, and an authenticated client."""

    lane: str
    bucket: str
    client: Any
    project: str | None = None
    credentials: Any = None


async def _phase_bucket(
    settings: Settings, secrets: SecretStore, job: JobSubmission, phase: str
) -> _PhaseBucket:
    """The estate check every bucket read shares: the handle must name this
    deployment's bucket, so no caller can select an arbitrary one."""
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
        return _PhaseBucket(
            "gcpbatch", estate.bucket, client, estate.project, credentials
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
        return _PhaseBucket("awsbatch", region.bucket, client)
    raise ValueError("no remote phase storage for this lane")


async def phase_storage(
    settings: Settings, secrets: SecretStore, job: JobSubmission, phase: str
) -> GcsStorage | S3Storage:
    located = await _phase_bucket(settings, secrets, job, phase)
    if located.lane == "gcpbatch":
        assert located.project is not None
        return GcsStorage(
            located.bucket,
            project=located.project,
            client=located.client,
            credentials=located.credentials,
        )
    return S3Storage(located.bucket, client=located.client, prefix=phase)


async def phase_named_store(
    settings: Settings, secrets: SecretStore, job: JobSubmission, phase: str
) -> NamedObjectStore:
    """445: the store a phase's VM pushes its live stream to (`live_prefix`)."""
    located = await _phase_bucket(settings, secrets, job, phase)
    if located.lane == "gcpbatch":
        assert located.project is not None
        return GcsNamedObjectStore(
            located.bucket, project=located.project, client=located.client
        )
    return S3NamedObjectStore(located.bucket, client=located.client, prefix=phase)


class _Lent:
    """The application's own storage, lent to a reader that closes what it opens:
    every method but `close`, so a request never tears down the shared client."""

    def __init__(self, storage: ObjectStorage) -> None:
        self._storage = storage

    def __getattr__(self, name: str) -> Any:
        if name == "close":
            raise AttributeError(name)
        return getattr(self._storage, name)


def _local_lane_storage(
    settings: Settings, default_storage: ObjectStorage | None
) -> ObjectStorage:
    """457: the deployment's own bucket; built only where no application storage
    exists to lend, since `GcsStorage` validates its bucket when constructed."""
    if default_storage is None:
        return build_object_storage(settings)
    return cast(ObjectStorage, _Lent(default_storage))


def lane_output_storage_for(
    settings: Settings,
    secrets: SecretStore,
    default_storage: ObjectStorage | None = None,
) -> LaneOutputStorage:
    """445: `phase_storage` as the locator's opener; None only for a lane with
    no remote tree. A batch handle this estate cannot open is unavailable, loudly."""

    async def open_phase(job: JobSubmission, phase: str) -> ObjectStorage | None:
        # 457: a local lane ships to this deployment's own bucket, with no batch handle.
        if job.environment in LOCAL_SHIP_LANES:
            return _local_lane_storage(settings, default_storage)
        if job.environment not in REMOTE_PHASE_LANES:
            return None
        try:
            return await phase_storage(settings, secrets, job, phase)
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning(
                "Cannot open lane output storage job=%s phase=%s: %s",
                job.job_id,
                phase,
                exc,
            )
            raise LaneOutputUnavailable(
                f"trial outputs are unavailable: {exc}"
            ) from exc

    return open_phase


def live_relay_store_for(settings: Settings, secrets: SecretStore) -> LiveRelayStore:
    """445: `phase_named_store` as the trial stream's opener; same rule as
    `lane_output_storage_for`: None for a lane with no relay, loud for a foreign one."""

    async def open_relay(job: JobSubmission, phase: str) -> NamedObjectStore | None:
        # No handle yet names no bucket: the job has not started, nothing is foreign.
        if job.environment not in REMOTE_PHASE_LANES or not job.external_ref:
            return None
        try:
            return await phase_named_store(settings, secrets, job, phase)
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning(
                "Cannot open live relay store job=%s phase=%s: %s",
                job.job_id,
                phase,
                exc,
            )
            raise LaneOutputUnavailable(f"live preview is unavailable: {exc}") from exc

    return open_relay


async def relayed_log_tail(
    job: JobSubmission,
    settings: Settings,
    secrets: SecretStore,
    scrub_log: Callable[[str], str] = scrub,
) -> JobLogRead:
    """445: the agent VM's `harbor.log` tail, read from the bucket the VM pushes
    it to; pending until the job has a handle and the VM has pushed once."""
    if not job.external_ref:
        return JobLogRead(phase="agent", status="pending")
    store = None
    try:
        store = await phase_named_store(settings, secrets, job, LIVE_RELAY_PHASE)
        reader = LiveRelayReader(store, job_id=job.job_id, phase=LIVE_RELAY_PHASE)
        data = await reader.log_tail()
    except Exception:  # noqa: BLE001 -- one phase's read cannot sink the log page
        logger.warning("Cannot read relayed log tail job=%s", job.job_id)
        return JobLogRead(phase="agent", status="unavailable")
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            with suppress(Exception):
                await close()
    if data is None:
        return JobLogRead(phase="agent", status="pending")
    # A full window may start mid-file (a VM image predating 414 layer 3 does
    # not drop the cut line itself): its first line could be half a credential.
    whole = complete_lines(data, drop_first=len(data) >= LOG_TAIL_BYTES)
    return log_tail(whole, "agent", scrub_log).model_copy(update={"streaming": True})


def local_log(
    job: JobSubmission,
    scrub_log: Callable[[str], str] = scrub,
    *,
    whole_lines: bool = False,
) -> JobLogRead:
    """`whole_lines` drops each file's unterminated last line: a running log
    may hold half a credential the scrubber cannot recognise (414)."""
    if not job.output_dir:
        return JobLogRead(phase="execution", status="missing")
    output = Path(job.output_dir)
    path = output / "harbor.log"
    # CLI snapshots retain logs directly; local runner output is <root>/jobs/<id>.
    if (
        not path.exists()
        and not path.is_symlink()
        and output.name == str(job.job_id)
        and output.parent.name == "jobs"
    ):
        path = output.parent.parent / "harbor.log"
    paths: list[tuple[str, Path]] = [("harbor.log", path)]
    omitted = False
    if output.is_dir():
        for filename in ("job.log", "trial.log", "exception.txt"):
            candidate = output / filename
            if candidate.exists() or candidate.is_symlink():
                paths.append((filename, candidate))
        for child in output.iterdir():
            if child.is_symlink():
                continue
            if child.is_dir():
                for filename in ("trial.log", "exception.txt"):
                    candidate = child / filename
                    if candidate.exists() or candidate.is_symlink():
                        paths.append((f"{child.name}/{filename}", candidate))
                        if len(paths) > MAX_LOG_FILES:
                            omitted = True
                            paths = paths[:MAX_LOG_FILES]
                            break
                if omitted:
                    break
    if omitted and (path.exists() or path.is_symlink()):
        paths = [("harbor.log", path)]
    chunks: list[tuple[str, bytes]] = []
    remaining = MAX_SOURCE_BYTES
    for name, candidate in paths:
        try:
            data = read_local_log_file(candidate, remaining + 1)
        except FileNotFoundError:
            continue
        if len(data) > remaining:
            return JobLogRead(phase="execution", status="too_large")
        if whole_lines:
            data = complete_lines(data)
        chunks.append((name, data))
        remaining -= len(data)
    if not chunks:
        return JobLogRead(phase="execution", status="missing")
    result = combined_log(chunks, "execution", scrub_log)
    return result.model_copy(update={"truncated": result.truncated or omitted})


def read_local_log_file(path: Path, limit: int) -> bytes:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("log must be a regular file")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("log must be a regular file")
        return stream.read(limit)


async def _shipped_log(
    storage: ObjectStorage, digest: str, scrub_log: Callable[[str], str]
) -> JobLogRead:
    try:
        return await retained_log(storage, digest, "execution", scrub_log)
    except Exception:
        logger.exception("Cannot read shipped job log digest=%s", digest)
        return JobLogRead(phase="execution", status="unavailable")
    finally:
        close = getattr(storage, "close", None)
        try:
            if close is not None:
                await close()
        except Exception:
            logger.warning("Shipped log storage cleanup failed digest=%s", digest)


async def read_job_logs(
    job: JobSubmission,
    phases: list[JobProviderPhase],
    settings: Settings,
    secrets: SecretStore,
    scrub_log: Callable[[str], str],
    cache_scope: tuple[str, str] | None = None,
    default_storage: ObjectStorage | None = None,
) -> list[JobLogRead]:
    status = getattr(job, "status", None)
    # Only an active execution streams: not a pending job, not one whose
    # terminal checkpoint is already durable (CodeRabbit, 418).
    running = (
        status == RunStatus.RUNNING and getattr(job, "terminal_status", None) is None
    )
    if job.environment not in REMOTE_PHASE_LANES:
        try:
            log = await asyncio.to_thread(
                local_log, job, scrub_log, whole_lines=running
            )
        except (OSError, ValueError):
            logger.exception("Cannot read local job log job=%s", job.job_id)
            return [JobLogRead(phase="execution", status="unavailable")]
        if running:
            # The docker lane's harbor.log is read as it grows (414 layer 3).
            if log.status == "missing":
                return [JobLogRead(phase="execution", status="pending")]
            return [log.model_copy(update={"streaming": True})]
        shipped = phase_output_digests(job, phases).get(LOCAL_SHIP_PHASE)
        if log.status == "missing" and shipped and job.environment in LOCAL_SHIP_LANES:
            # 457: the worker shipped the folder and removed it; the tree holds the log.
            shipped_in = _local_lane_storage(settings, default_storage)
            return [await _shipped_log(shipped_in, shipped, scrub_log)]
        return [log]
    digests = phase_output_digests(job, phases)
    reference = {}
    try:
        reference = json.loads(job.external_ref or "{}")
    except (ValueError, TypeError):
        logger.warning("Cannot decode job handle job=%s", job.job_id)
    result = []
    streaming_agent = running and not digests.get("agent")
    if streaming_agent:
        result.append(await relayed_log_tail(job, settings, secrets, scrub_log))
    for phase, digest in sorted(digests.items()):
        if not digest:
            if phase == "agent" and streaming_agent:
                continue  # the streaming row stands in for the pending digest
            result.append(JobLogRead(phase=phase, status="missing"))
            continue
        key = None
        if cache_scope is not None and isinstance(reference, dict):
            location = (
                reference.get(phase) if job.environment == "awsbatch" else reference
            )
            location = location if isinstance(location, dict) else {}
            storage_identity = json.dumps(
                {name: location.get(name) for name in ("project", "region", "bucket")}
            )
            estate = digest_bytes(
                getattr(settings, job.environment).model_dump_json().encode()
            )
            key = (
                *cache_scope,
                str(job.job_id),
                phase,
                digest,
                estate,
                digest_bytes(storage_identity.encode()),
            )
            cached = _LOG_CACHE.get(key)
            if cached is not None:
                _LOG_CACHE.move_to_end(key)
                result.append(cached)
                continue
        storage = None
        try:
            storage = await phase_storage(settings, secrets, job, phase)
            log = await retained_log(storage, digest, phase, scrub_log)
            if key is not None:
                cache_log(key, log)
            result.append(log)
        except Exception:
            logger.exception(
                "Cannot read retained job log job=%s phase=%s", job.job_id, phase
            )
            result.append(JobLogRead(phase=phase, status="unavailable"))
        finally:
            if storage is not None:
                try:
                    await storage.close()
                except Exception:
                    logger.warning(
                        "Log storage cleanup failed job=%s phase=%s", job.job_id, phase
                    )
                    if key is not None:
                        _LOG_CACHE.pop(key, None)
                    result[-1] = JobLogRead(phase=phase, status="unavailable")
    return result
