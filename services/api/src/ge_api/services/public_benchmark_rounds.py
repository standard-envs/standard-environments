"""Register Run scores inputs before answering a signed-in rounds request."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    CustomBenchmark,
    PublicBenchmarkRoundAsk,
    PublicBenchmarkRounds,
    PublicBenchmarkRoundWatch,
    StoredBenchmarkRounds,
)
from ge_api.services.custom_benchmark_run_scores import public_rounds_answer
from ge_api.services.public_benchmark_round_inputs import Watch, round_inputs
from ge_api.services.task_access import public_benchmark
from ge_api.services.task_keys import SIGNED_IN_KEY

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Request:
    """The request token, publication scope and stored page seen together."""

    token: int
    live: bool | None
    generation: int | None
    computed_at: datetime | None


async def _request(session: AsyncSession, benchmark_id: UUID) -> _Request | None:
    """Keep the request even if the benchmark or its header has disappeared."""
    ask, header = PublicBenchmarkRoundAsk, StoredBenchmarkRounds
    row = (
        await session.execute(
            sa.select(
                ask.request_seq,
                public_benchmark(),
                header.generation,
                header.computed_at,
            )
            .select_from(ask)
            .outerjoin(
                CustomBenchmark, CustomBenchmark.benchmark_id == ask.benchmark_id
            )
            .outerjoin(header, header.benchmark_id == ask.benchmark_id)
            .where(ask.benchmark_id == benchmark_id)
        )
    ).one_or_none()
    return _Request(*row) if row is not None else None


async def _register(
    session: AsyncSession, benchmark_id: UUID, added: set[Watch]
) -> None:
    """Add new edges without losing old ones and wake a fresh snapshot."""
    ask = PublicBenchmarkRoundAsk
    pairs = sa.select(
        sa.literal(benchmark_id),
        sa.func.unnest(text_array(kind for kind, _ in added)),
        sa.func.unnest(uuid_array(source for _, source in added)),
    )
    await session.execute(
        insert(PublicBenchmarkRoundWatch).from_select(
            ["benchmark_id", "kind", "source_id"], pairs
        )
    )
    await session.execute(
        sa.update(ask)
        .where(ask.benchmark_id == benchmark_id)
        .values(request_seq=sa.text("DEFAULT"))
    )


async def _publish(
    session: AsyncSession,
    benchmark_id: UUID,
    request: _Request,
    answer: dict[str, Any] | None,
    obsolete: set[Watch],
) -> None:
    """Replace the grant, retire unused inputs and acknowledge the checked token."""
    watch, grant, ask = (
        PublicBenchmarkRoundWatch,
        PublicBenchmarkRounds,
        PublicBenchmarkRoundAsk,
    )
    if obsolete:
        await session.execute(
            sa.delete(watch).where(
                watch.benchmark_id == benchmark_id,
                in_arrays(
                    (watch.kind, watch.source_id),
                    text_array(kind for kind, _ in obsolete),
                    uuid_array(source for _, source in obsolete),
                ),
            )
        )
    await session.execute(sa.delete(grant).where(grant.benchmark_id == benchmark_id))
    if answer is not None:
        session.add(
            grant(
                benchmark_id=benchmark_id,
                key=SIGNED_IN_KEY,
                generation=request.generation,
                computed_at=request.computed_at,
                request_seq=request.token,
                answer=answer,
            )
        )
    await session.execute(
        sa.delete(ask).where(
            ask.benchmark_id == benchmark_id, ask.request_seq == request.token
        )
    )


async def _serve_rounds(
    factory: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> None:
    """Compute outside the writer lock and discard a superseded or served request."""
    watch = PublicBenchmarkRoundWatch
    async with factory.begin() as reader:
        await reader.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        request = await _request(reader, benchmark_id)
        if request is None:
            return
        rows = await reader.execute(
            sa.select(watch.kind, watch.source_id).where(
                watch.benchmark_id == benchmark_id
            )
        )
        seen = {(kind, source) for kind, source in rows}
        inputs: set[Watch] = set()
        answer = None
        if request.live and request.generation is not None:
            inputs = await round_inputs(reader, benchmark_id)
            if inputs <= seen:
                benchmark = await reader.get(CustomBenchmark, benchmark_id)
                assert benchmark is not None
                checked = await public_rounds_answer(reader, benchmark)
                if checked is not None:
                    _, answer = checked

    async with factory.begin() as writer:
        await writer.execute(sa.text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        # TRUNCATE takes its table locks before pass three. Take ours in that order too.
        await writer.execute(
            sa.text(
                "LOCK TABLE custom_benchmarks, stored_benchmark_rounds "
                "IN ACCESS SHARE MODE"
            )
        )
        await writer.execute(sa.select(sa.func.pg_advisory_xact_lock(870, 1)))
        current = await _request(writer, benchmark_id)
        if current is None or current.token != request.token:
            return
        if current != request:
            raise RuntimeError(
                "Run scores header or scope changed without a new request"
            )
        if added := inputs - seen:
            await _register(writer, benchmark_id, added)
        else:
            await _publish(writer, benchmark_id, request, answer, seen - inputs)


async def drain_public_round_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Serve each outstanding benchmark independently and retry failed requests."""
    async with factory() as session:
        ids = list(
            await session.scalars(sa.select(PublicBenchmarkRoundAsk.benchmark_id))
        )
    failed = False
    for benchmark_id in ids:
        try:
            await _serve_rounds(factory, benchmark_id)
        except Exception:  # noqa: BLE001 -- keep serving unrelated benchmarks
            logger.exception("public rounds ask failed benchmark=%s", benchmark_id)
            failed = True
    return bool(ids), failed
