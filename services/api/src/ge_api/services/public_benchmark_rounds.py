"""Register Run scores inputs before answering public and authorized requests."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    AuthorizedBenchmarkRounds,
    CustomBenchmark,
    PublicBenchmarkRoundAsk,
    PublicBenchmarkRounds,
    PublicBenchmarkRoundWatch,
    RunGroup,
    StoredBenchmarkRounds,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import custom_benchmark_run_scores as scores
from ge_api.services.authorized_analyze_grants import (
    GRANT_PRIORITY_MEMBER,
    GRANT_PRIORITY_OWNER,
    GRANT_PRIORITY_SHARE,
    benchmark_audiences,
    benchmark_sharing,
)
from ge_api.services.identity import DatabasePrincipalRepository, read_principals
from ge_api.services.leaderboard_groups import visible_run_scope
from ge_api.services.public_benchmark_round_inputs import Watch, round_inputs
from ge_api.services.run_group_freshness import rounds_candidates
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.task_access import is_live_public, public_benchmark
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Principal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Request:
    """The request token, publication scope and stored page seen together."""

    token: int
    public: bool | None
    generation: int | None
    computed_at: datetime | None


async def _request(session: AsyncSession, benchmark_id: UUID) -> _Request | None:
    """Keep the request even if the benchmark or its header has disappeared."""
    ask, header = PublicBenchmarkRoundAsk, StoredBenchmarkRounds
    row = (
        await session.execute(
            sa.select(
                ask.request_seq,
                sa.case(
                    (CustomBenchmark.deletion_started_at.is_(None), public_benchmark())
                ),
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


async def _common_scope(
    session: AsyncSession, benchmark: CustomBenchmark, owner: Principal
) -> bool:
    """A stand-in cannot rule out the reader's own extra run or missing trial."""
    if is_live_public(benchmark):
        return True
    outside = sa.exists().where(
        RunGroup.custom_benchmark_id == benchmark.benchmark_id,
        sa.and_(*visible_run_scope(benchmark, owner)).is_not(True),
    )
    if await session.scalar(sa.select(outside)):
        return False
    header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
    assert header is not None
    candidates = await rounds_candidates(
        session,
        benchmark,
        header.generation,
        tuple(header.page_trial_ids),
        owner,
        None,
        repeatable=True,
    )
    return candidates == []


type _Grant = PublicBenchmarkRounds | AuthorizedBenchmarkRounds


async def _answers(
    session: AsyncSession, benchmark: CustomBenchmark, request: _Request
) -> list[_Grant]:
    """Prefer the signed-in page, then prove each narrower audience independently."""
    from ge_api.services.board_keys import _stand_ins

    bid = benchmark.benchmark_id
    public = await scores.public_rounds_answer(session, benchmark)
    if public is not None:
        held, answer = public
        return [
            PublicBenchmarkRounds(
                benchmark_id=bid,
                key=SIGNED_IN_KEY,
                generation=held.generation,
                computed_at=held.computed_at,
                request_seq=request.token,
                answer=answer,
            )
        ]

    owner = await DatabasePrincipalRepository.read_principal(
        session, benchmark.owner_id
    )
    if owner is None:
        # Even for admins, viewer_sees_no_extra_run needs the owner to compare
        # visible runs. Without that proof the GET computes scores live.
        return []
    shared, team = (
        await session.execute(
            sa.select(*benchmark_sharing()).where(CustomBenchmark.benchmark_id == bid)
        )
    ).one()
    admin = next(p for p, key in _stand_ins() if key == EVIDENCE_KEY)
    common = await _common_scope(session, benchmark, owner)
    grants: list[_Grant] = []

    async def grant(priority: int, key: str, viewer: Principal) -> None:
        """Publish the same complete stored page the checked GET would serve."""
        checked = await scores.checked_stored_rounds(
            session, benchmark, viewer, limit=None
        )
        if isinstance(checked, str):
            return
        held, page = checked
        grants.append(
            AuthorizedBenchmarkRounds(
                benchmark_id=bid,
                key=key,
                priority=priority,
                organization_id=benchmark.organization_id
                if priority == GRANT_PRIORITY_MEMBER
                else None,
                generation=held.generation,
                computed_at=held.computed_at,
                request_seq=request.token,
                answer=page.model_dump(mode="json"),
            )
        )

    for priority, key, viewer in benchmark_audiences(
        benchmark, owner, admin, shared=shared, team=team
    ):
        if priority == GRANT_PRIORITY_OWNER or common:
            await grant(priority, key, viewer)

    if shared and not any(
        isinstance(row, AuthorizedBenchmarkRounds)
        and row.priority == GRANT_PRIORITY_SHARE
        for row in grants
    ):
        recipients = await session.scalars(
            sa.select(CustomBenchmarkShare.user_id).where(
                CustomBenchmarkShare.benchmark_id == bid
            )
        )
        for uid, recipient in (await read_principals(session, recipients)).items():
            if uid != owner.user_id and not recipient.is_admin:
                await grant(GRANT_PRIORITY_SHARE, f"user:{uid}", recipient)
    return grants


async def _publish(
    session: AsyncSession,
    benchmark_id: UUID,
    request: _Request,
    grants: list[_Grant],
    obsolete: set[Watch],
) -> None:
    """Replace the grants, retire unused inputs and acknowledge the checked token."""
    watch, ask = PublicBenchmarkRoundWatch, PublicBenchmarkRoundAsk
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
    for grant in (PublicBenchmarkRounds, AuthorizedBenchmarkRounds):
        await session.execute(
            sa.delete(grant).where(grant.benchmark_id == benchmark_id)
        )
    session.add_all(grants)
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
        grants: list[_Grant] = []
        if request.public is not None and request.generation is not None:
            inputs = await round_inputs(reader, benchmark_id)
            if inputs <= seen:
                benchmark = await reader.get(CustomBenchmark, benchmark_id)
                assert benchmark is not None
                grants = await _answers(reader, benchmark, request)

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
            await _publish(writer, benchmark_id, request, grants, seen - inputs)


_SEED_MISSING_ASKS = sa.text(f"""
INSERT INTO public_benchmark_round_asks (benchmark_id)
SELECT b.benchmark_id FROM custom_benchmarks b
JOIN stored_benchmark_rounds h USING (benchmark_id)
WHERE b.deletion_started_at IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM public_benchmark_rounds p WHERE p.benchmark_id = b.benchmark_id
  )
  AND (
      NOT EXISTS (
          SELECT 1 FROM authorized_benchmark_rounds a
          WHERE a.benchmark_id = b.benchmark_id
      )
      OR (
          EXISTS (
              SELECT 1 FROM custom_benchmark_shares s
              WHERE s.benchmark_id = b.benchmark_id
          )
          AND NOT EXISTS (
              SELECT 1 FROM authorized_benchmark_rounds a
              WHERE a.benchmark_id = b.benchmark_id
                AND a.priority = {GRANT_PRIORITY_SHARE}
          )
      )
  )
ON CONFLICT DO NOTHING
""")


async def seed_missing_round_asks(factory: async_sessionmaker[AsyncSession]) -> None:
    """Recover unserved headers and shared ones still missing a share grant."""
    async with factory.begin() as session:
        await session.execute(_SEED_MISSING_ASKS)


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
