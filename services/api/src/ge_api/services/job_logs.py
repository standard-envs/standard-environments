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
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.async_tasks import await_without_cancelling
from ge_api.db.tables import JobProviderPhase, JobSubmission, UserCredential
from ge_api.services.credentials import live_secrets
from ge_api.services.job_log_redaction import (
    JobLogRedactionMissing,
    JobLogRedactionUncertified,
    load_job_log_redaction_materials,
)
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
from ge_core.adapters.factory import build_object_storage, gcp_worker_credentials
from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.config import Settings, StorageBackend
from ge_core.gcp_batch.handle import tree_location
from ge_core.gcp_batch.manifest import CasLocation
from ge_core.gcp_batch.objects import GcsNamedObjectStore, NamedObjectStore
from ge_core.layer_manifest import (
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    read_layer_manifest,
)
from ge_core.live_relay import LOG_TAIL_BYTES, LiveRelayReader, complete_lines
from ge_core.models.credential import CredentialKind, CredentialRole
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import Scrubber, has_credential_shape, is_sensitive_key, scrub
from ge_core.storage_stream import CorruptObject, TooLarge, read_exactly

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


class ScrubberRefused(ValueError):
    """A run's stored rows rule out its exact scrubber, so no retry builds one."""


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
            return await await_without_cancelling(asyncio.create_task(read()))
        finally:
            self.active.remove(principal)


LOG_READS = LogReadAdmission()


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
            raise ScrubberRefused("gateway route does not belong to this job")
        materials.extend(
            await _vault_material(store, job.gateway_route.secret_ref, by_pattern)
        )
    if not job.submitted_by:
        if ids:
            raise ScrubberRefused("bound credentials have no owner")
        return Scrubber(materials), digest_bytes(json.dumps(materials).encode())
    for credential_id in ids:
        credential = await session.get(UserCredential, credential_id)
        if credential is None or credential.user_id != job.submitted_by:
            raise ScrubberRefused("bound credential is unavailable")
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


#: What the stored rows decide, as against an outage: a revoked or erased key, a capture
#: revoked, uncertified or over the job's limits, a broken binding, a lost vault blob.
# Review, shown invalid: `SecretNotFound` is no transient error to refuse on. The vault
# raises it only for an object it does not hold, `live_secrets` skips it, and so it
# reaches here only from the run's own key or route blob (`_vault_material`).
_REFUSALS = (
    ScrubberRefused,
    LogPreviewWithheld,
    JobLogRedactionUncertified,
    JobLogRedactionMissing,
    SecretNotFound,
)


async def run_scrubber(
    session: AsyncSession, secrets: SecretStore, job_id: UUID | None
) -> Callable[[str], str] | None:
    """The run's exact credential scrubber, joined with its source agent run's for a
    regrade; an empty one for a trial no job ran, None when either cannot be built."""
    try:
        return await build_run_scrubber(session, secrets, job_id)
    except ScrubberRefused:
        return None


async def build_run_scrubber(
    session: AsyncSession, secrets: SecretStore, job_id: UUID | None
) -> Callable[[str], str] | None:
    """`run_scrubber`, telling its two failures apart: `ScrubberRefused` when the stored
    rows rule the scrubber out, None when an outage did and a retry may build it."""
    if job_id is None:
        return Scrubber()
    # Reloaded whole: the scrubber walks the row's eager relationships.
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    if job is None:
        return None
    # A regrade serves the files its source agent run wrote, that run's keys included.
    jobs: list[JobSubmission | None] = [job]
    if job.source_agent_job_id not in (None, job_id):
        jobs.append(
            await session.get(
                JobSubmission, job.source_agent_job_id, populate_existing=True
            )
        )
    built: list[Scrubber] = []
    for row in jobs:
        try:
            if row is None:
                raise ScrubberRefused("source agent run is gone")
            # Review (PR 1899), shown invalid: a run since 2026-09-29 keeps no key copy,
            # so this skips a released gateway key or a missing blob as its log read
            # does (`run-submission.md`); refusing would withhold every finished run's
            # files. A revoked or deleted credential still refuses.
            scrubber, _fingerprint = await credential_scrubber(session, secrets, row)
        except Exception as error:  # noqa: BLE001 -- no exact scrub, nothing served
            logger.warning(
                "no exact scrubber for run %s: %s", job_id, type(error).__name__
            )
            if isinstance(error, _REFUSALS):
                raise ScrubberRefused(type(error).__name__) from None
            return None
        built.append(scrubber)
    return built[0] if len(built) == 1 else Scrubber.combine(built)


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
    """A shipped tree's logs, scrubbed whole and cut to their tail: the manifest's
    sizes decide `too_large` before any byte moves, and each log is verified."""
    try:
        raw = await read_layer_manifest(storage, digest, max_bytes=MAX_MANIFEST_BYTES)
    except (TooLarge, CorruptObject) as exc:
        raise ValueError("invalid output manifest") from exc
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
    if any(entry.digest is None or entry.size is None for entry in selected):
        raise ValueError("log entry has no digest")
    if sum(entry.size or 0 for entry in selected) > MAX_SOURCE_BYTES:
        return JobLogRead(phase=phase, status="too_large")

    def read() -> JobLogRead:
        """The selected log objects, verified and combined (blocking)."""
        chunks = [(entry.path, _verified_log(storage, entry)) for entry in selected]
        return combined_log(chunks, phase, scrub_log)

    result = await asyncio.to_thread(read)
    return result.model_copy(update={"truncated": result.truncated or omitted})


def _verified_log(storage: ObjectStorage, entry: LayerEntry) -> bytes:
    """One log's bytes, read to the end so the content address is checked."""
    assert entry.digest is not None and entry.size is not None
    try:
        with storage.open_reader(entry.digest, expected_size=entry.size) as source:
            return read_exactly(source, entry.size)
    except CorruptObject as exc:
        raise ValueError("invalid log digest") from exc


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

    bucket: str
    client: Any
    project: str
    credentials: Any


async def _phase_bucket(
    settings: Settings, job: JobSubmission, phase: str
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
        from ge_core.gcs_http import gcs_client

        credentials = await gcp_worker_credentials(settings)
        client = await asyncio.to_thread(
            gcs_client,
            project=estate.project,
            credentials=credentials,
            http_pool_size=settings.storage.http_pool_size,
        )
        return _PhaseBucket(estate.bucket, client, estate.project, credentials)
    raise ValueError("no remote phase storage for this lane")


async def phase_storage(
    settings: Settings, job: JobSubmission, phase: str
) -> GcsStorage:
    """The shared CAS holding a GCP Batch job's phase trees (a pre-U9 job's were
    copied into it), checked against this estate."""
    located = await _phase_bucket(settings, job, phase)
    try:
        reference = json.loads(job.external_ref or "{}")
        store = settings.storage
        cas = (
            CasLocation(bucket=store.bucket, project=store.project)
            if store.backend is StorageBackend.GCS and store.bucket and store.project
            else None
        )
        recorded = reference.get("trees")
        location = tree_location(
            CasLocation.model_validate(recorded) if recorded else None, cas=cas
        )
        if location != cas:
            raise ValueError("phase trees do not match configured estate")
        return GcsStorage(
            location.bucket,
            project=location.project,
            client=located.client,
            credentials=located.credentials,
        )
    except BaseException:
        # No store is returned, so nothing else will close this client (Codex PR 620).
        await asyncio.to_thread(located.client.close)
        raise


async def phase_named_store(
    settings: Settings, job: JobSubmission, phase: str
) -> NamedObjectStore:
    """445: the store a phase's VM pushes its live stream to (`live_prefix`)."""
    located = await _phase_bucket(settings, job, phase)
    return GcsNamedObjectStore(
        located.bucket, project=located.project, client=located.client
    )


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
            return await phase_storage(settings, job, phase)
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


def live_relay_store_for(settings: Settings) -> LiveRelayStore:
    """445: `phase_named_store` as the trial stream's opener; same rule as
    `lane_output_storage_for`: None for a lane with no relay, loud for a foreign one."""

    async def open_relay(job: JobSubmission, phase: str) -> NamedObjectStore | None:
        # No handle yet names no bucket: the job has not started, nothing is foreign.
        if job.environment not in REMOTE_PHASE_LANES or not job.external_ref:
            return None
        try:
            return await phase_named_store(settings, job, phase)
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
    scrub_log: Callable[[str], str] = scrub,
) -> JobLogRead:
    """445: the agent VM's `harbor.log` tail, read from the bucket the VM pushes
    it to; pending until the job has a handle and the VM has pushed once."""
    if not job.external_ref:
        return JobLogRead(phase="agent", status="pending")
    store = None
    try:
        store = await phase_named_store(settings, job, LIVE_RELAY_PHASE)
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
    default_storage: ObjectStorage | None = None,
) -> list[JobLogRead]:
    """Each phase's log for *job*, scrubbed by *scrub_log*."""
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
    result = []
    streaming_agent = running and not digests.get("agent")
    if streaming_agent:
        result.append(await relayed_log_tail(job, settings, scrub_log))
    for phase, digest in sorted(digests.items()):
        if not digest:
            if phase == "agent" and streaming_agent:
                continue  # the streaming row stands in for the pending digest
            result.append(JobLogRead(phase=phase, status="missing"))
            continue
        storage = None
        try:
            storage = await phase_storage(settings, job, phase)
            result.append(await retained_log(storage, digest, phase, scrub_log))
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
                    result[-1] = JobLogRead(phase=phase, status="unavailable")
    return result
