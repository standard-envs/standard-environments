"""Per-capture secret-store copies preserve exact scrubbing inputs after rotation."""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Exists

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobLogRedactionContext,
    JobLogRedactionCredential,
    UserCredential,
)
from ge_api.services.credentials import lock_secret_registry
from ge_api.services.gateway_cleanup_selection import cleanup_selected, cleanup_version
from ge_core.ports.gateway_cleanup import CleanupRequest, CleanupVersion
from ge_core.ports.secrets import SecretNotFound, SecretStore

MAX_CONTEXT_BYTES = 1024 * 1024
MAX_CONTEXTS = 128
MAX_JOB_CONTEXT_BYTES = 16 * 1024 * 1024
_UNAVAILABLE_CONTEXT = {"format": "ge-log-redaction-unavailable/v1"}


class JobLogRedactionUnavailable(ValueError):
    """A recorded capture cannot supply its complete redaction context."""


class JobLogRedactionUncertified(JobLogRedactionUnavailable):
    """Uncertified diagnostics stay hidden while execution may continue."""


class JobLogRedactionMissing(JobLogRedactionUnavailable):
    """A recorded capture's blob is gone from the vault, so no retry reads it."""


def _encode_materials(materials: Sequence[str]) -> str:
    if isinstance(materials, str) or not all(
        isinstance(item, str) for item in materials
    ):
        raise ValueError("redaction materials must be a sequence of strings")
    unique: set[str] = set()
    minimum_bytes = 2
    for material in materials:
        if len(material) > MAX_CONTEXT_BYTES:
            return json.dumps(_UNAVAILABLE_CONTEXT)
        if material in unique:
            continue
        minimum_bytes += len(material) + 2 + (2 if unique else 0)
        if minimum_bytes > MAX_CONTEXT_BYTES:
            return json.dumps(_UNAVAILABLE_CONTEXT)
        unique.add(material)
    payload = json.dumps(sorted(unique), ensure_ascii=True)
    if len(payload.encode()) > MAX_CONTEXT_BYTES:
        return json.dumps(_UNAVAILABLE_CONTEXT)
    return payload


async def refuse_revoked_credentials(
    session: AsyncSession, credential_ids: Collection[UUID]
) -> None:
    """Under the registry lock, refuse a launch whose injected key was revoked."""
    ids = set(credential_ids)
    usable_ids = set(
        await session.scalars(
            sa.select(UserCredential.credential_id).where(
                UserCredential.credential_id.in_(ids),
                UserCredential.revoked_at.is_(None),
            )
        )
    )
    if usable_ids != ids:
        raise JobLogRedactionUnavailable("injected credential is no longer available")


# Review (2026-09-30): no production path writes contexts since runs keep no key copy,
# but pre-2026-09-29 rows still exist; tests seed legacy captures through this
# writer so their fixtures keep the exact shape production wrote.
async def record_job_log_redaction_context(
    session: AsyncSession,
    secret_store: SecretStore,
    job_id: UUID,
    materials: Sequence[str],
    *,
    diagnostics_unavailable: bool = False,
    credential_ids: Sequence[UUID] = (),
) -> JobLogRedactionContext:
    """Append a capture before launch; the caller commits before starting execution."""
    payload = (
        json.dumps(_UNAVAILABLE_CONTEXT)
        if diagnostics_unavailable
        else _encode_materials(materials)
    )
    await lock_secret_registry(session)
    ids = set(credential_ids)
    await refuse_revoked_credentials(session, ids)
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobLogRedactionContext)
        .where(JobLogRedactionContext.job_id == job_id)
    )
    if count is not None and count > MAX_CONTEXTS:
        # An overflow row already makes this job permanently unreadable.
        previous = await session.scalar(
            sa.select(JobLogRedactionContext)
            .where(JobLogRedactionContext.job_id == job_id)
            .limit(1)
        )
        assert previous is not None
        return previous
    if count == MAX_CONTEXTS:
        payload = json.dumps(_UNAVAILABLE_CONTEXT)
    # A rolled-back insert leaves only an orphan, deleted when a worker starts.
    ref = await secret_store.put(payload)
    context = JobLogRedactionContext(context_id=uuid4(), job_id=job_id, secret_ref=ref)
    session.add(context)
    await session.flush()
    session.add_all(
        JobLogRedactionCredential(
            context_id=context.context_id, credential_id=credential_id
        )
        for credential_id in ids
    )
    await session.flush()
    return context


async def load_job_log_redaction_refs(
    session: AsyncSession, job_id: UUID
) -> list[str] | None:
    """Return validated capture secret refs in one query, or None when none exist."""
    records = list(
        await session.execute(
            sa.select(
                JobLogRedactionContext.secret_ref,
                JobLogRedactionContext.invalidated_at,
                revoked_log_context().label("revoked"),
            )
            .where(JobLogRedactionContext.job_id == job_id)
            .order_by(JobLogRedactionContext.context_id)
            .limit(MAX_CONTEXTS + 1)
        )
    )
    if not records:
        return None
    if any(revoked for _, _, revoked in records):
        raise JobLogRedactionUncertified("capture credential was revoked or erased")
    if any(invalidated_at is not None for _, invalidated_at, _ in records):
        raise JobLogRedactionUncertified("capture material was revoked")
    if len(records) > MAX_CONTEXTS:
        raise JobLogRedactionUncertified("job redaction context count exceeds limit")
    return [ref for ref, _, _ in records]


async def read_job_log_redaction_materials(
    secret_store: SecretStore, refs: Sequence[str]
) -> list[str]:
    """Read and validate recorded capture blobs from *secret_store* without DB I/O."""
    materials: set[str] = set()
    total_bytes = 0
    for ref in refs:
        try:
            payload = await secret_store.get(ref)
            size = len(payload.encode())
            total_bytes += size
            if size > MAX_CONTEXT_BYTES:
                raise ValueError("redaction context exceeds size limit")
            if total_bytes > MAX_JOB_CONTEXT_BYTES:
                raise JobLogRedactionUncertified(
                    "job redaction context size exceeds limit"
                )
            values = json.loads(payload)
            if values == _UNAVAILABLE_CONTEXT:
                raise JobLogRedactionUncertified(
                    "capture is not certified for diagnostic previews"
                )
            if not isinstance(values, list) or not all(
                isinstance(item, str) for item in values
            ):
                raise ValueError("invalid redaction context")
        except JobLogRedactionUncertified:
            raise
        except SecretNotFound:
            raise JobLogRedactionMissing(
                "recorded log redaction context is unavailable"
            ) from None
        except Exception:
            raise JobLogRedactionUnavailable(
                "recorded log redaction context is unavailable"
            ) from None
        materials.update(values)
    return sorted(materials)


async def load_job_log_redaction_materials(
    session: AsyncSession, secret_store: SecretStore, job_id: UUID
) -> list[str] | None:
    """Return every recorded capture, or None when this job has no capture context."""
    refs = await load_job_log_redaction_refs(session, job_id)
    if refs is None:
        return None
    return await read_job_log_redaction_materials(secret_store, refs)


def revoked_log_context() -> Exists:
    """A context whose credential was revoked or deleted; the purge and its
    gate share it."""
    return sa.exists(
        sa.select(JobLogRedactionCredential.association_id)
        .outerjoin(UserCredential)
        .where(
            JobLogRedactionCredential.context_id == JobLogRedactionContext.context_id,
            sa.or_(
                JobLogRedactionCredential.credential_id.is_(None),
                UserCredential.revoked_at.is_not(None),
            ),
        )
    )


async def purge_revoked_job_log_contexts(
    session: AsyncSession,
    secret_store: SecretStore,
    *,
    limit: int = 32,
    refused: list[UUID] | None = None,
    request: CleanupRequest | None = None,
    attempted: set[CleanupVersion] | None = None,
    refused_versions: list[CleanupVersion] | None = None,
    successful_versions: set[CleanupVersion] | None = None,
) -> int:
    """Delete a bounded batch; failed refs rotate behind unattempted work and join
    *refused*, which a caller paging through the rows passes back to skip them."""
    contexts = list(
        await session.scalars(
            sa.select(JobLogRedactionContext)
            .where(
                JobLogRedactionContext.purged_at.is_(None),
                (
                    cleanup_selected(JobLogRedactionContext, request, attempted or ())
                    if request is not None
                    else sa.not_(
                        JobLogRedactionContext.context_id
                        == sa.any_(uuid_array(refused or []))
                    )
                ),
                sa.or_(
                    JobLogRedactionContext.invalidated_at.is_not(None),
                    revoked_log_context(),
                ),
            )
            .order_by(
                JobLogRedactionContext.purge_attempted_at.asc().nulls_first(),
                JobLogRedactionContext.context_id,
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    purged = 0
    for context in contexts:
        version = cleanup_version(context)
        if attempted is not None:
            attempted.add(version)
        moment = datetime.now(UTC)
        context.invalidated_at = context.invalidated_at or moment
        context.purge_attempted_at = moment
        try:
            await secret_store.delete(context.secret_ref)
        except Exception:
            if refused is not None:
                refused.append(context.context_id)
            if refused_versions is not None:
                refused_versions.append(version)
            continue
        context.purged_at = moment
        if successful_versions is not None:
            successful_versions.add(version)
        purged += 1
    await session.flush()
    return purged
