"""Leased live comparison reads reuse the authoritative scoring and metrics readers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api import leaderboard_admission
from ge_api.comparison_contracts import ComparisonSelection
from ge_api.db.tables import (
    ComparisonRead,
    ComparisonSourceVersion,
    CustomBenchmark,
    SyncAuthorizationEpoch,
    SyncReadGrant,
)
from ge_api.schemas import ObservabilitySnapshotRead
from ge_api.services.custom_benchmark_leaderboard import benchmark_leaderboard
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkNotFound,
    load_owned,
    owned_detail,
)
from ge_api.services.leaderboard_groups import read_groups
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound
from ge_api.services.leaderboard_sort import parse_sort
from ge_api.services.observability import indexed_snapshot, trial_set
from ge_core.ports.identity import Principal

logger = logging.getLogger(__name__)
REQUEST_TTL = timedelta(minutes=10)
LEASE_SECONDS = 30
MAX_REQUESTS_PER_USER = 32
MAX_ACTIVE_REQUESTS = 256
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_ATTEMPTS = 5
CLEANUP_SECONDS = 60


async def _clean_requests(session: AsyncSession, now: datetime) -> None:
    """Remove inactive payloads and their otherwise orphaned derived grants."""
    expired = list(
        await session.scalars(
            sa.select(ComparisonRead.snapshot_id)
            .where(ComparisonRead.renewed_at < now - REQUEST_TTL)
            .order_by(ComparisonRead.snapshot_id)
            .with_for_update(skip_locked=True)
        )
    )
    await session.execute(
        sa.delete(ComparisonRead).where(ComparisonRead.snapshot_id.in_(expired))
    )
    # MVCC hides an uncommitted grant from this DELETE; its absent source row
    # cannot cause cleanup to delete a concurrently inserted uncommitted grant.

    await session.execute(
        sa.delete(SyncReadGrant).where(
            SyncReadGrant.resource_kind == "comparison",
            sa.or_(
                SyncReadGrant.resource_id.in_(expired),
                ~sa.exists().where(
                    ComparisonRead.snapshot_id == SyncReadGrant.resource_id
                ),
            ),
        )
    )
    stale = list(
        await session.scalars(
            sa.select(ComparisonRead.snapshot_id)
            .where(
                ComparisonRead.generation > ComparisonRead.published_generation,
                ComparisonRead.dirty_since < now - REQUEST_TTL,
                ComparisonRead.document.is_not(None),
            )
            .order_by(ComparisonRead.snapshot_id)
            .with_for_update(skip_locked=True)
        )
    )
    await session.execute(
        sa.update(ComparisonRead)
        .where(ComparisonRead.snapshot_id.in_(stale))
        .values(document=None, state="pending")
    )


async def register_comparisons(
    session: AsyncSession,
    principal: Principal,
    selections: list[ComparisonSelection],
    epoch: int,
) -> list[dict[str, str]]:
    """Admit viewer-owned work without scoring or changing the caller's read
    policies."""
    now = datetime.now(UTC)
    readable = []
    for selection in selections:
        if selection.candidate_ids is not None and any(
            not value or len(value) > 256 for value in selection.candidate_ids
        ):
            continue
        try:
            benchmark = await load_owned(
                session, principal, selection.benchmark_id, edit=False
            )
        except CustomBenchmarkNotFound:
            continue
        if benchmark.deletion_started_at is None:
            readable.append(selection)
    if not readable:
        return []
    # Only admission/count/grant writes share this lock; policy reads precede it.
    # The authorization router's epoch check rejects intervening policy changes.
    await session.execute(sa.text("SELECT pg_advisory_xact_lock(68231341)"))
    allowed = []
    for selection in readable:
        key = selection.request_key()
        row = await session.scalar(
            sa.select(ComparisonRead)
            .where(
                ComparisonRead.user_id == principal.user_id,
                ComparisonRead.request_key == key,
            )
            .with_for_update()
        )
        inactive = row is not None and row.renewed_at < now - REQUEST_TTL
        if row is None or inactive:
            counts = (
                await session.execute(
                    sa.select(
                        sa.func.count(),
                        sa.func.count().filter(
                            ComparisonRead.user_id == principal.user_id
                        ),
                    )
                    .select_from(ComparisonRead)
                    .where(ComparisonRead.renewed_at >= now - REQUEST_TTL)
                )
            ).one()
            if counts[0] >= MAX_ACTIVE_REQUESTS or counts[1] >= MAX_REQUESTS_PER_USER:
                continue
        if row is None:
            row = ComparisonRead(
                user_id=principal.user_id,
                benchmark_id=selection.benchmark_id,
                request_key=key,
                group_id=selection.group_id,
                partition_id=selection.partition_id,
                revision=selection.revision,
                offset=selection.offset,
                candidate_ids=selection.candidate_ids,
                sort=selection.sort,
                authorization_epoch=epoch,
            )
            session.add(row)
            await session.flush()
        elif row.authorization_epoch != epoch or inactive:
            row.authorization_epoch = epoch
            row.generation += 1
            row.document = None
            row.state = "pending"
            row.attempts = 0
            row.available_at = now
            row.dirty_since = now
        elif (
            row.state != "unavailable"
            and row.attempts >= MAX_ATTEMPTS
            and row.available_at <= now
        ):
            row.attempts = 0
            row.available_at = now
            row.state = "ready" if row.document is not None else "pending"
        row.renewed_at = now
        await session.flush()
        statement = insert(SyncReadGrant).values(
            user_id=principal.user_id,
            resource_kind="comparison",
            resource_id=row.snapshot_id,
            epoch=epoch,
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["user_id", "resource_kind", "resource_id"],
                set_={"epoch": epoch},
            )
        )
        allowed.append({"request_key": key, "snapshot_id": str(row.snapshot_id)})
    return allowed


async def renew_comparisons(
    session: AsyncSession, principal: Principal, request_keys: list[str], epoch: int
) -> list[dict[str, str]]:
    """Renew mounted keys and promptly request fresh publication after epoch loss."""
    rows = list(
        await session.scalars(
            sa.select(ComparisonRead).where(
                ComparisonRead.user_id == principal.user_id,
                ComparisonRead.request_key.in_(request_keys),
            )
        )
    )
    selections = [
        ComparisonSelection(
            benchmark_id=row.benchmark_id,
            group_id=row.group_id,
            partition_id=row.partition_id,
            revision=row.revision,
            offset=row.offset,
            candidate_ids=row.candidate_ids,
            sort=row.sort,
        )
        for row in rows
    ]
    return await register_comparisons(session, principal, selections, epoch)


def _bounded_document_size(value: Any, limit: int) -> int:
    """Stop counting encoded bytes as soon as the remaining document budget fails."""
    encoded_bytes = 0
    for chunk in json.JSONEncoder(default=str, ensure_ascii=False).iterencode(value):
        encoded_bytes += len(chunk.encode("utf-8"))
        if encoded_bytes > limit:
            raise ValueError("comparison_read_limit")
    return encoded_bytes


async def comparison_document(
    session: AsyncSession,
    principal: Principal,
    selection: ComparisonSelection,
    *,
    source_version: int | None = None,
) -> dict[str, Any]:
    """Compute exactly the existing visible page and supported row observation
    inputs."""
    from ge_api.services.custom_benchmark_reads import benchmark_read

    detail = await owned_detail(session, principal, selection.benchmark_id)
    if detail.benchmark.deletion_started_at is not None:
        raise CustomBenchmarkNotFound("benchmark deletion has started")
    groups = await read_groups(session, detail.benchmark, principal, summary_only=True)
    effective_group_id = selection.group_id
    if effective_group_id is None and groups.groups:
        effective_group_id = groups.groups[0].group_id
    page = await benchmark_leaderboard(
        session,
        detail.benchmark,
        principal,
        revision=selection.revision,
        group_id=effective_group_id,
        partition_id=selection.partition_id,
        limit=50,
        offset=selection.offset,
        sort=parse_sort(selection.sort or []),
    )
    # Analyze intentionally includes all graded evidence, including incomplete-round
    # attempts.
    candidates: dict[str, set[UUID]] = {}
    for row in [*page.items, *page.incomplete]:
        key = f"row:{row.configuration_id}"
        candidates[key] = {item.trial_id for item in row.evidence}
        for item in row.evidence:
            candidates.setdefault(f"{key}/run:{item.group_id}", set()).add(
                item.trial_id
            )
    selected = selection.candidate_ids
    if selected is None:
        selected = (
            [f"row:{page.items[0].configuration_id}"]
            if page.items
            else (
                [f"row:{page.incomplete[0].configuration_id}"]
                if page.incomplete
                else []
            )
        )
    metrics: dict[str, Any] = {}
    document = {
        "version": 1,
        "source_version": source_version,
        "benchmark": benchmark_read(
            detail.benchmark,
            detail.task_count,
            principal,
            edit_granted=detail.edit_granted,
        ).model_dump(mode="json"),
        "groups": groups.model_dump(mode="json"),
        "page": page.model_dump(mode="json"),
        "metrics": metrics,
    }
    encoded_bytes = _bounded_document_size(document, MAX_DOCUMENT_BYTES)
    for key in selected:
        if key in metrics or key not in candidates or not candidates[key]:
            continue
        try:
            snapshot = await indexed_snapshot(
                session, principal, "trials", trial_set(sorted(candidates[key]))
            )
        except HTTPException as exc:
            if exc.status_code == 413:
                continue
            raise
        # Entry braces replace the empty metrics braces; later entries add ", ".
        remaining = MAX_DOCUMENT_BYTES - encoded_bytes + (0 if metrics else 2)
        _bounded_document_size({key: snapshot}, remaining)
        metric = ObservabilitySnapshotRead.model_validate(snapshot).model_dump(
            mode="json", exclude_unset=True
        )
        del snapshot
        entry_bytes = _bounded_document_size({key: metric}, remaining)
        encoded_bytes += entry_bytes - (0 if metrics else 2)
        metrics[key] = metric
    return document


@dataclass(frozen=True)
class _ComparisonLease:
    """Carry the captured request and publication guards across transactions."""

    snapshot_id: UUID
    lease_id: UUID
    source_version: int
    generation: int
    epoch: int
    user_id: str
    selection: ComparisonSelection


async def _lease_comparison(session: AsyncSession) -> _ComparisonLease | None:
    """Lock one eligible request and capture its lease and publication guards."""
    now = datetime.now(UTC)
    lease_id = uuid4()
    source_changed = ComparisonSourceVersion.version != ComparisonRead.source_version
    eligible = sa.and_(
        ComparisonRead.available_at <= now,
        sa.or_(source_changed, ComparisonRead.attempts < MAX_ATTEMPTS),
    )
    selected = await session.execute(
        sa.select(ComparisonRead, ComparisonSourceVersion.version)
        .join(
            ComparisonSourceVersion,
            ComparisonSourceVersion.benchmark_id == ComparisonRead.benchmark_id,
        )
        .where(
            sa.or_(
                ComparisonRead.generation > ComparisonRead.published_generation,
                source_changed,
            ),
            ComparisonRead.renewed_at >= now - REQUEST_TTL,
            eligible,
        )
        # Attempts move behind older work; pending writes retain queue position.
        # New source versions reset retry admission, never its backoff.
        .order_by(ComparisonRead.available_at, ComparisonRead.snapshot_id)
        .with_for_update(of=ComparisonRead, skip_locked=True)
        .limit(1)
    )
    result = selected.first()
    if result is None:
        return None
    row, source_version = result
    if source_version != row.source_version:
        row.attempts = 0
        row.source_version = source_version
        if row.generation == row.published_generation:
            row.generation += 1
            row.dirty_since = now
    row.lease_id = lease_id
    row.available_at = now + timedelta(seconds=LEASE_SECONDS)
    row.attempts += 1
    return _ComparisonLease(
        snapshot_id=row.snapshot_id,
        lease_id=lease_id,
        source_version=source_version,
        generation=row.generation,
        epoch=row.authorization_epoch,
        user_id=row.user_id,
        selection=ComparisonSelection(
            benchmark_id=row.benchmark_id,
            group_id=row.group_id,
            partition_id=row.partition_id,
            revision=row.revision,
            offset=row.offset,
            candidate_ids=row.candidate_ids,
            sort=row.sort,
        ),
    )


async def _build_leased_comparison(
    sessions: async_sessionmaker[AsyncSession],
    resolve: Callable[[str], Awaitable[Principal | None]],
    lease: _ComparisonLease,
) -> tuple[dict[str, Any] | None, str | None]:
    """Build outside queue locks and classify refusal or computation failure."""
    document = None
    failure = None
    try:
        async with asyncio.timeout(leaderboard_admission.DEADLINE_SECONDS):
            principal = await resolve(lease.user_id)
            if principal is None:
                raise CustomBenchmarkNotFound("viewer unavailable")
            async with sessions() as session:
                await session.execute(sa.text("SET LOCAL statement_timeout = '10s'"))
                document = await comparison_document(
                    session,
                    principal,
                    lease.selection,
                    source_version=lease.source_version,
                )
    except (
        CustomBenchmarkNotFound,
        BenchmarkRevisionNotFound,
        HTTPException,
        ValueError,
    ) as exc:
        failure = "unavailable"
        logger.info("comparison preparation refused type=%s", type(exc).__name__)
    except Exception as exc:
        failure = "failed"
        logger.warning("comparison preparation failed type=%s", type(exc).__name__)
    return document, failure


async def _publish_comparison(
    session: AsyncSession,
    lease: _ComparisonLease,
    document: dict[str, Any] | None,
    failure: str | None,
) -> None:
    """Lock publication dependencies in order and publish only unchanged authority."""
    # Source writes lock counter then snapshot; parent deletion must finish
    # before either publication lock, or wait until publication commits.
    benchmark_id = await session.scalar(
        sa.select(CustomBenchmark.benchmark_id)
        .where(CustomBenchmark.benchmark_id == lease.selection.benchmark_id)
        .with_for_update(read=True, key_share=True)
    )
    if benchmark_id is None:
        return
    current_source_version = await session.scalar(
        sa.select(ComparisonSourceVersion.version)
        .where(ComparisonSourceVersion.benchmark_id == benchmark_id)
        .with_for_update(read=True)
    )
    row = await session.scalar(
        sa.select(ComparisonRead)
        .where(
            ComparisonRead.snapshot_id == lease.snapshot_id,
            ComparisonRead.lease_id == lease.lease_id,
        )
        .with_for_update()
    )
    if row is None:
        return
    current_epoch = await session.scalar(
        sa.select(SyncAuthorizationEpoch.version).where(
            SyncAuthorizationEpoch.id == 1, SyncAuthorizationEpoch.enabled.is_(True)
        )
    )
    if (
        current_source_version == lease.source_version
        and row.generation == lease.generation
        and row.authorization_epoch == lease.epoch
        and current_epoch == lease.epoch
    ):
        if document is not None:
            row.document = document
            row.state = "ready"
            row.published_generation = lease.generation
            row.updated_at = datetime.now(UTC)
            row.dirty_since = None
        elif row.document is None:
            row.state = failure or "failed"
    row.lease_id = None
    row.available_at = datetime.now(UTC) + timedelta(seconds=min(60, 2**row.attempts))


async def prepare_comparison_once(
    sessions: async_sessionmaker[AsyncSession],
    resolve: Callable[[str], Awaitable[Principal | None]],
) -> bool:
    """Lease one request and atomically publish only its unchanged generation."""
    async with sessions() as session, session.begin():
        lease = await _lease_comparison(session)
        if lease is None:
            return False
    document, failure = await _build_leased_comparison(sessions, resolve, lease)
    async with sessions() as session, session.begin():
        await _publish_comparison(session, lease, document, failure)
    return True


async def run_comparison_preparation(
    sessions: async_sessionmaker[AsyncSession],
    resolve: Callable[[str], Awaitable[Principal | None]],
    stop: asyncio.Event,
) -> None:
    """Keep one aggregate computation in flight and expire inactive derived payloads."""
    last_cleanup = float("-inf")
    while not stop.is_set():
        try:
            clock = asyncio.get_running_loop().time()
            if clock - last_cleanup >= CLEANUP_SECONDS:
                last_cleanup = clock
                async with sessions() as session, session.begin():
                    await _clean_requests(session, datetime.now(UTC))
            worked = await prepare_comparison_once(sessions, resolve)
        except Exception as exc:
            logger.warning(
                "comparison preparation queue failed type=%s", type(exc).__name__
            )
            worked = False
        if not worked:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)
