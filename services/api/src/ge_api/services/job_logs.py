"""Read bounded job-level Harbor logs even when no trial was created."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import stat
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload, selectinload

from ge_api.db.tables import (
    JobGatewayRoute,
    JobProviderPhase,
    JobSubmission,
    PluginRunGatewayRoute,
    Trial,
    UserCredential,
)
from ge_api.performance import (
    count_scrubber_secret,
    count_shared_secret,
    measure_stage,
)
from ge_api.services import credentials as _credentials_service
from ge_api.services.credentials import (
    current_secrets,
    secret_reference_attributes,
)
from ge_api.services.job_log_redaction import (
    JobLogRedactionMissing,
    JobLogRedactionUncertified,
    load_job_log_redaction_refs,
    read_job_log_redaction_materials,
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
from ge_cli_core.scrubber import Scrubber, nested_secrets, scrub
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
from ge_core.models.credential import CredentialRole
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject, TooLarge, read_exactly

logger = logging.getLogger(__name__)
MAX_LOG_BYTES = 256 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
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


async def plugin_gateway_secret_refs(
    session: AsyncSession, job_id: UUID
) -> tuple[str, ...]:
    """Return every role gateway secret ref registered for *job_id* in one query."""
    columns = [
        getattr(PluginRunGatewayRoute, attr)
        for attr in secret_reference_attributes(PluginRunGatewayRoute)
    ]
    result = await session.execute(
        sa.select(*columns)
        .where(PluginRunGatewayRoute.run_id == job_id)
        .order_by(PluginRunGatewayRoute.role)
    )
    refs = [ref for row in result.all() for ref in row if ref is not None]
    return tuple(dict.fromkeys(refs))


#: Load options keeping only the two job relationships the scrubber reads.
SCRUBBER_JOB_OPTIONS = (
    raiseload("*"),
    selectinload(JobSubmission.gateway_route),
    selectinload(JobSubmission.credentials),
)


@dataclass(frozen=True)
class _SecretTarget:
    """Plain credential fields retained across `before_io` without ORM detachment."""

    credential_id: UUID
    secret_ref: str
    revoked_at: datetime | None


@dataclass(frozen=True)
class _ScrubberInputs:
    """Database inputs for one job's scrubber, safe after session close."""

    job_id: UUID
    by_pattern: bool
    submitted_by: str | None
    capture_refs: tuple[str, ...] | None
    gateway_refs: tuple[str, ...]
    credential_ids: tuple[UUID, ...]
    saved_targets: tuple[_SecretTarget, ...] | None


def _gateway_refs_from_job(job: JobSubmission) -> list[str]:
    """Extract gateway route secret refs from an already-loaded *job*."""
    refs: list[str] = []
    gateway_route = getattr(job, "gateway_route", None)
    if gateway_route is not None:
        if gateway_route.job_id != job.job_id:
            logger.warning(
                "gateway route job mismatch for %s: %s",
                job.job_id,
                gateway_route.job_id,
            )
        for attr in secret_reference_attributes(JobGatewayRoute):
            ref = getattr(gateway_route, attr, None)
            if ref is not None:
                refs.append(ref)
    return refs


async def gateway_redaction_materials(
    session: AsyncSession, store: SecretStore, job: JobSubmission
) -> list[str]:
    """Resolve every gateway role secret for *job*; skip deleted vault blobs."""
    refs = _gateway_refs_from_job(job)
    refs.extend(await plugin_gateway_secret_refs(session, job.job_id))
    return await _read_gateway_materials(store, refs)


async def _read_gateway_materials(
    store: SecretStore, refs: list[str] | tuple[str, ...]
) -> list[str]:
    """Fetch every unique gateway ref concurrently, skipping deleted vault blobs."""
    reads = await asyncio.gather(
        *(_vault_material(store, ref) for ref in dict.fromkeys(refs)),
        return_exceptions=True,
    )
    materials: list[str] = []
    for read in reads:
        if isinstance(read, BaseException):
            raise read
        materials.extend(read)
    return materials


#: Saved-key reads now running, by store and reference. A read leaves when it ends, so
#: no secret is kept here between requests (Code rule 13).
_SAVED_KEY_READS: dict[tuple[int, str], asyncio.Task[str]] = {}


class _SavedKeys:
    """One build's view of people's saved keys: a key some other build is reading now
    is waited on, since each saved key's reference is written once, never again."""

    def __init__(self, store: SecretStore) -> None:
        """Wrap the store the build reads."""
        self._store = store
        self._reads: dict[str, asyncio.Task[str]] = {}

    async def get(self, ref: str) -> str:
        """Wait on this build's read of *ref*, else on one running, else start one. A
        shared read that fails is read again here, so a failure stays with one build."""
        if ref in self._reads:
            return await asyncio.shield(self._reads[ref])
        key = (id(self._store), ref)
        # Review note: a read that hangs holds every build that joined it; none is on
        # record, so it gets no time limit (Code rule 12). Sharing is safe only while no
        # writer puts a new value at a reference a person's key already has: a waiting
        # build would not mask it. `credentials.py` gives each replacement a new one.
        running = _SAVED_KEY_READS.get(key)
        if running is not None:
            with suppress(Exception):
                secret = await asyncio.shield(running)
                count_shared_secret()
                self._reads[ref] = running
                return secret
        count_scrubber_secret()
        read = self._reads[ref] = asyncio.create_task(self._store.get(ref))
        if key not in _SAVED_KEY_READS:
            _SAVED_KEY_READS[key] = read

            def _drop(task: asyncio.Task[str], *, _key: tuple[int, str] = key) -> None:
                """Drop finished read and retrieve its error for abandoned tasks."""
                _SAVED_KEY_READS.pop(_key, None)
                if not task.cancelled():
                    task.exception()

            read.add_done_callback(_drop)
        return await asyncio.shield(read)


class _CountedSecrets:
    """One scrubber build's secret store: each ref is read once, counted as
    `scrubber_secrets`, and a repeat waits on that same read."""

    def __init__(self, store: SecretStore) -> None:
        """Wrap the store the build reads."""
        self._store = store
        self._reads: dict[str, asyncio.Task[str]] = {}
        self.saved_keys = _SavedKeys(store)

    # Review note: a read never has two waiters that can be cancelled apart. The memo
    # lives in one build call, whose builds run in turn with distinct refs per gather,
    # and a caller's timeout or shield covers the whole call. Nothing retries a failed
    # read, since a build error returns None at once and a miss leads to a new ref.
    async def get(self, ref: str) -> str:
        """Start and count *ref*'s read the first time, then wait on that one read."""
        if ref not in self._reads:
            count_scrubber_secret()
            self._reads[ref] = asyncio.create_task(self._store.get(ref))
        return await self._reads[ref]

    # Review note: only `_timed_build` and `_build_run_scrubber` build this, through
    # `__init__`, and nothing copies or pickles it, so `_store` is always set; `_Lent`
    # forwards the same way.
    def __getattr__(self, name: str) -> Any:
        """Pass every other store method through unchanged."""
        return getattr(self._store, name)


def _saved_keys(store: SecretStore) -> SecretStore:
    """The shared view of a build's counted store, for people's saved keys only: a mint
    writes a run's gateway key again at one reference, often from another process."""
    return cast(SecretStore, cast(_CountedSecrets, store).saved_keys)


_ScrubberBuild = Callable[
    [AsyncSession, SecretStore, JobSubmission],
    Coroutine[Any, Any, tuple[Scrubber, str]],
]


def _timed_build(build: _ScrubberBuild) -> _ScrubberBuild:
    """Time a scrubber build as `scrubber_ms` and count each vault read it makes."""

    @functools.wraps(build)
    async def timed(
        session: AsyncSession, store: SecretStore, job: JobSubmission
    ) -> tuple[Scrubber, str]:
        """Run the build inside the scrubber stage on a counted store, reusing the
        caller's store when it is already counted."""
        if not isinstance(store, _CountedSecrets):
            store = cast(SecretStore, _CountedSecrets(store))
        with measure_stage("scrubber_ms"):
            return await build(session, store, job)

    return timed


async def _load_saved_targets(
    session: AsyncSession,
    credential_ids: tuple[UUID, ...],
    submitted_by: str | None,
) -> tuple[_SecretTarget, ...]:
    """Load bound and owner credential rows as plain values, deduplicated by ref."""
    targets: dict[str, _SecretTarget] = {}
    for credential_id in credential_ids:
        credential = await session.get(UserCredential, credential_id)
        if credential is None or (
            submitted_by is not None and credential.user_id != submitted_by
        ):
            continue
        targets.setdefault(
            credential.secret_ref,
            _SecretTarget(
                credential.credential_id,
                credential.secret_ref,
                credential.revoked_at,
            ),
        )
    if submitted_by:
        for credential in await _credentials_service.list_credentials(
            session, user_id=submitted_by, include_revoked=True
        ):
            targets.setdefault(
                credential.secret_ref,
                _SecretTarget(
                    credential.credential_id,
                    credential.secret_ref,
                    credential.revoked_at,
                ),
            )
    return tuple(targets.values())


async def _load_scrubber_inputs(
    session: AsyncSession, job: JobSubmission
) -> _ScrubberInputs:
    """Gather all database inputs for *job*'s scrubber before vault I/O starts."""
    try:
        refs = await load_job_log_redaction_refs(session, job.job_id)
        capture_refs: tuple[str, ...] | None = tuple(refs) if refs is not None else None
    except JobLogRedactionUncertified:
        # STA-115: revoked/uncertified captures fall back to live keys plus shapes.
        capture_refs = None
    gateway_refs = _gateway_refs_from_job(job)
    gateway_refs.extend(await plugin_gateway_secret_refs(session, job.job_id))
    by_pattern = bool(job.log_redaction_by_pattern)
    submitted_by = getattr(job, "submitted_by", None)
    credential_for = getattr(job, "credential_for", None)
    credential_ids = (
        tuple(bound_id for role in CredentialRole if (bound_id := credential_for(role)))
        if callable(credential_for)
        else ()
    )
    saved_targets: tuple[_SecretTarget, ...] | None = None
    if capture_refs is None or by_pattern:
        saved_targets = await _load_saved_targets(session, credential_ids, submitted_by)
    return _ScrubberInputs(
        job_id=job.job_id,
        by_pattern=by_pattern,
        submitted_by=submitted_by,
        capture_refs=capture_refs,
        gateway_refs=tuple(dict.fromkeys(gateway_refs)),
        credential_ids=credential_ids,
        saved_targets=saved_targets,
    )


async def _read_scrubber_materials(
    session: AsyncSession,
    store: SecretStore,
    inputs: _ScrubberInputs,
    *,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> tuple[Scrubber, str]:
    """Read vault secrets for *inputs*; re-release on a rare legacy capture miss."""
    captured: list[str] | None = None
    if inputs.capture_refs is not None:
        try:
            captured = await read_job_log_redaction_materials(
                store, inputs.capture_refs
            )
        except (JobLogRedactionUncertified, JobLogRedactionMissing):
            # STA-115: missing/uncertified capture blobs fall back to live keys.
            captured = None
    materials = list(captured or [])
    materials.extend(await _read_gateway_materials(store, inputs.gateway_refs))
    if captured is not None and not inputs.by_pattern:
        return scrubber_for_materials(materials)
    targets = inputs.saved_targets
    if targets is None:
        fallback_ids = tuple(inputs.credential_ids)
        targets = await _load_saved_targets(session, fallback_ids, inputs.submitted_by)
        if before_io is not None:
            await before_io()
    saved = _saved_keys(store)
    materials.extend(
        await current_secrets(
            session,
            saved,
            cast(list[UserCredential], list(targets)),
            before_io=before_io,
        )
    )
    return scrubber_for_materials(materials)


@_timed_build
async def credential_scrubber(
    session: AsyncSession, store: SecretStore, job: JobSubmission
) -> tuple[Scrubber, str]:
    """Scrub with remaining live vault secrets plus shapes; never refuse key removal."""
    inputs = await _load_scrubber_inputs(session, job)
    return await _read_scrubber_materials(session, store, inputs)


async def run_scrubber(
    session: AsyncSession,
    secrets: SecretStore,
    job_id: UUID | None,
    *,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> Callable[[str], str] | None:
    """Run scrubber joined with its source agent run for a regrade; None on outage."""
    return await build_run_scrubber(session, secrets, job_id, before_io=before_io)


async def _load_missing_source_targets(
    session: AsyncSession, job: JobSubmission
) -> tuple[_SecretTarget, ...]:
    """Load source and grading owners' saved credential rows as plain values."""
    owners = {job.submitted_by} if job.submitted_by else set()
    retry_of_trial_id = getattr(job, "retry_of_trial_id", None)
    if retry_of_trial_id is not None:
        trial = await session.get(Trial, retry_of_trial_id)
        if trial is not None and trial.submitted_by:
            owners.add(trial.submitted_by)
    targets: dict[str, _SecretTarget] = {}
    for owner in sorted(owners):
        for credential in await _credentials_service.list_credentials(
            session, user_id=owner, include_revoked=True
        ):
            targets.setdefault(
                credential.secret_ref,
                _SecretTarget(
                    credential.credential_id,
                    credential.secret_ref,
                    credential.revoked_at,
                ),
            )
    return tuple(targets.values())


@_timed_build
async def _missing_source_scrubber(
    session: AsyncSession, store: SecretStore, job: JobSubmission
) -> tuple[Scrubber, str]:
    """Missing-source fallback: source and grading owners' live/revoked
    keys plus shapes."""
    targets = await _load_missing_source_targets(session, job)
    saved = _saved_keys(store)
    materials = await current_secrets(
        session, saved, cast(list[UserCredential], list(targets))
    )
    return scrubber_for_materials(materials)


async def build_run_scrubber_with_fingerprint(
    session: AsyncSession,
    secrets: SecretStore,
    job_id: UUID | None,
    *,
    build_scrubber: Callable[
        [AsyncSession, SecretStore, JobSubmission],
        Coroutine[Any, Any, tuple[Scrubber, str]],
    ] = credential_scrubber,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> tuple[Scrubber, str] | None:
    """Build run scrubber and digest with source run (warns if absent); None if down."""
    if job_id is None:
        return Scrubber(), digest_bytes(b"[]")
    # Load only the two relationships the scrubber walks.
    job = await session.get(
        JobSubmission,
        job_id,
        populate_existing=True,
        options=SCRUBBER_JOB_OPTIONS,
    )
    if job is None:
        return None
    return await _build_run_scrubber(
        session,
        secrets,
        job,
        job_id,
        build_scrubber=build_scrubber,
        before_io=before_io,
    )


async def build_run_scrubber_for_job(
    session: AsyncSession,
    secrets: SecretStore,
    job: JobSubmission,
    *,
    build_scrubber: Callable[
        [AsyncSession, SecretStore, JobSubmission],
        Coroutine[Any, Any, tuple[Scrubber, str]],
    ] = credential_scrubber,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> Scrubber | None:
    """Build a loaded job's scrubber with source join; None when it cannot be built."""
    result = await _build_run_scrubber(
        session,
        secrets,
        job,
        job.job_id,
        build_scrubber=build_scrubber,
        before_io=before_io,
    )
    return None if result is None else result[0]


async def _build_run_scrubber(
    session: AsyncSession,
    secrets: SecretStore,
    job: JobSubmission,
    job_id: UUID,
    *,
    build_scrubber: Callable[
        [AsyncSession, SecretStore, JobSubmission],
        Coroutine[Any, Any, tuple[Scrubber, str]],
    ] = credential_scrubber,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> tuple[Scrubber, str] | None:
    """Build the source-joined scrubber from one loaded job row."""
    # A regrade's two builds share one counted store, so a shared key is read once.
    # Review note: every build passed here is a `_timed_build` (`credential_scrubber`,
    # the default and `trial_display`'s), so these reads count inside `scrubber_ms`.
    secrets = cast(SecretStore, _CountedSecrets(secrets))
    # A regrade serves files its source agent run wrote, that run's live keys too.
    jobs: list[JobSubmission] = [job]
    source_missing = False
    source_agent_job_id = getattr(job, "source_agent_job_id", None)
    if source_agent_job_id not in (None, job_id):
        source_job = await session.get(
            JobSubmission,
            source_agent_job_id,
            populate_existing=True,
            options=SCRUBBER_JOB_OPTIONS,
        )
        if source_job is not None:
            jobs.append(source_job)
        else:
            logger.warning(
                "source agent job %s missing for regrade %s",
                source_agent_job_id,
                job_id,
            )
            source_missing = True
    if build_scrubber is credential_scrubber:
        return await _build_default_run_scrubber(
            session,
            secrets,
            jobs,
            job,
            job_id,
            source_missing=source_missing,
            before_io=before_io,
        )
    fallback: tuple[Scrubber, str] | None = None
    if source_missing:
        try:
            fallback = await _missing_source_scrubber(session, secrets, job)
        except Exception as error:  # noqa: BLE001 -- vault or database outage
            logger.warning(
                "no exact scrubber for run %s: %s", job_id, type(error).__name__
            )
            return None
    built: list[Scrubber] = []
    fingerprints: list[str] = []
    for row in jobs:
        try:
            scrubber, fingerprint = await build_scrubber(session, secrets, row)
        except Exception as error:  # noqa: BLE001 -- vault or database outage
            logger.warning(
                "no exact scrubber for run %s: %s", job_id, type(error).__name__
            )
            return None
        built.append(scrubber)
        fingerprints.append(fingerprint)
    if fallback is not None:
        built.append(fallback[0])
        fingerprints.append(fallback[1])
    if len(built) == 1:
        return built[0], fingerprints[0]
    return Scrubber.combine(built), digest_bytes(json.dumps(fingerprints).encode())


async def _build_default_run_scrubber(
    session: AsyncSession,
    secrets: SecretStore,
    jobs: list[JobSubmission],
    job: JobSubmission,
    job_id: UUID,
    *,
    source_missing: bool,
    before_io: Callable[[], Awaitable[None]] | None,
) -> tuple[Scrubber, str] | None:
    """Load DB inputs for all rows, call *before_io*, then read vault secrets."""
    with measure_stage("scrubber_ms"):
        try:
            all_inputs = [await _load_scrubber_inputs(session, row) for row in jobs]
            fallback_targets = (
                await _load_missing_source_targets(session, job)
                if source_missing
                else None
            )
        except Exception as error:  # noqa: BLE001 -- vault or database outage
            logger.warning(
                "no exact scrubber for run %s: %s", job_id, type(error).__name__
            )
            return None
        if before_io is not None:
            await before_io()
        built: list[Scrubber] = []
        fingerprints: list[str] = []
        try:
            for inputs in all_inputs:
                scrubber, fingerprint = await _read_scrubber_materials(
                    session, secrets, inputs, before_io=before_io
                )
                built.append(scrubber)
                fingerprints.append(fingerprint)
            if fallback_targets is not None:
                saved = _saved_keys(secrets)
                materials = await current_secrets(
                    session,
                    saved,
                    cast(list[UserCredential], list(fallback_targets)),
                    before_io=before_io,
                )
                scrubber, fingerprint = scrubber_for_materials(materials)
                built.append(scrubber)
                fingerprints.append(fingerprint)
        except Exception as error:  # noqa: BLE001 -- vault or database outage
            logger.warning(
                "no exact scrubber for run %s: %s", job_id, type(error).__name__
            )
            return None
    if len(built) == 1:
        return built[0], fingerprints[0]
    return Scrubber.combine(built), digest_bytes(json.dumps(fingerprints).encode())


async def build_run_scrubber(
    session: AsyncSession,
    secrets: SecretStore,
    job_id: UUID | None,
    *,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> Callable[[str], str] | None:
    """Build the run's scrubber; None when a vault or database outage stopped it."""
    result = await build_run_scrubber_with_fingerprint(
        session, secrets, job_id, before_io=before_io
    )
    return None if result is None else result[0]


async def _vault_material(store: SecretStore, secret_ref: str) -> list[str]:
    """The material behind `secret_ref`, or empty when the blob was deleted."""
    try:
        return [await store.get(secret_ref)]
    except SecretNotFound:
        return []


def scrubber_for_materials(materials: list[str]) -> tuple[Scrubber, str]:
    scrubber = Scrubber(materials)
    for material in materials:
        for secret in nested_secrets(material):
            scrubber.register(secret)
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
        # A lane client opened for this request mints its token and opens its
        # connection on this GET.
        with measure_stage("bucket_ms"):
            raw = await read_layer_manifest(storage, digest)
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

        with measure_stage("bucket_ms"):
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
