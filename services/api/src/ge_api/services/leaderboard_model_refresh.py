"""Mark model setups on their owner's rebuild events; store their pages and boards."""

import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import retry_beside
from ge_api.db.base import uuid_array
from ge_api.db.read_each import reading
from ge_api.db.tables import (
    CustomBenchmark,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services.analyze_parts import (
    COVERED,
    DATA,
    HELD,
    SCORE,
    SCORED,
    CountedBy,
    clear_mark,
    hold_mark,
    mark_boards,
    marks_of,
    scored_changes,
)

# Review (PR 04b, this import closes a loop through analyze_stats) does not hold: this
# module already imported analyze_rebuild (`request_rebuilds`), analyze_stats imports it
# at load too, and it loads only leaf modules, so no import order cycles.
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.leaderboard_model_groups import build_model_group_settings
from ge_api.services.lock_order import reach
from ge_api.services.model_setup_tables import (
    SETUP_KINDS,
    lock_setup,
    setup_kind,
)
from ge_api.services.pass_timing import (
    DRAIN_BOARD_TIMING,
    drain_board_lap,
    pass_count,
    pass_lap,
    pass_marks,
)
from ge_api.services.run_groups import canonical_run_group_digest

logger = logging.getLogger(__name__)


def _setup_builder() -> sa.ColumnElement[str | None]:
    """Who a setup is built as: a benchmark's current owner, a personal setup's creator
    ('' once gone), and the community pool (NULL) for a public dataset setup."""
    return sa.case(
        (LeaderboardModelSettings.kind == "benchmark", CustomBenchmark.owner_id),
        (
            LeaderboardModelSettings.kind == "custom",
            sa.func.coalesce(LeaderboardModelSettings.created_by, ""),
        ),
        else_=sa.null(),
    )


async def setup_boards(
    session: AsyncSession, kind: str, settings_ids: Iterable[UUID]
) -> list[UUID]:
    """The board of each of these setups that keeps one; one holding a group but not
    built yet gets a placeholder (a row holding only its mark) to mark and watch."""
    setup = SETUP_KINDS[kind]
    table, column = setup.table, setup.owner_column
    ids = sorted(set(settings_ids))
    if not ids:
        return []
    owner = setup.settings_column
    held = (
        await session.execute(
            sa.select(LeaderboardModelSettings.id, owner).where(
                LeaderboardModelSettings.id == sa.any_(uuid_array(ids)),
                sa.exists().where(
                    LeaderboardModelGroup.settings_id == LeaderboardModelSettings.id
                ),
            )
        )
    ).all()
    if held:
        # Two marks of one new setup race here: the later takes the earlier's row.
        await session.execute(
            insert(cast(sa.Table, table.__table__)).on_conflict_do_nothing(),
            [
                {
                    "settings_id": settings_id,
                    column: owner_id,
                    "trial_ids": [],
                    "run_group_ids": [],
                }
                for settings_id, owner_id in held
            ],
        )
    # A setup whose groups were all removed keeps its row until the rebuild drops it.
    return list(
        await session.scalars(
            sa.select(table.board_id).where(
                table.settings_id == sa.any_(uuid_array(ids))
            )
        )
    )


async def mark_setups(
    session: AsyncSession,
    kind: str,
    settings_ids: Iterable[UUID],
    why: str = DATA,
    changes: Sequence[tuple[str, str, Iterable[str]]] = (),
) -> None:
    """Mark these setups for their owner's rebuild and their boards stale (a definition
    mark when the groups changed); a going run's score marks only the boards, held."""
    ids = list(settings_ids)
    reach(session, "marks")
    # Review (score means held, said in three places) does not hold: that is `SCORE`'s
    # own meaning, a job scored in a run still going, which only the drain's going
    # branch writes; this and `mark_boards` act on that one reason.
    # The run's end marks `data`, which makes the setup owe its pass then.
    if why != SCORE:
        refreshed = await session.scalars(
            sa.update(LeaderboardModelSettings)
            .where(LeaderboardModelSettings.id == sa.any_(uuid_array(ids)))
            .values(dirty=True, updated_at=sa.func.clock_timestamp())
            .returning(LeaderboardModelSettings)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        # Populate held ORM rows from the same write, including the database stamp.
        refreshed.all()
    await mark_boards(session, await setup_boards(session, kind, ids), why, changes)


def setup_families(definition: Mapping[str, Any]) -> set[tuple[str, str]] | None:
    """The task families a model setup saved; None when it reads its tasks as they are
    now: it follows its members, or a saved task has no family (an older save)."""
    if definition.get("follows_members"):
        return None
    families = definition.get("task_families", {})
    held: set[tuple[str, str]] = set()
    for task_id in definition.get("task_ids", []):
        family = families.get(str(task_id))
        if family is None:
            return None
        held.add((family[0], family[1]))
    return held


async def mark_model_group_settings(
    session: AsyncSession,
    kind: str,
    owner_id: UUID,
    why: str = DATA,
    changes: Sequence[tuple[str, str, Iterable[str]]] = (),
    *,
    families: Collection[tuple[str, str]] | None = None,
    counted: CountedBy | None = None,
    held_only: bool = False,
) -> bool:
    """Mark an owner's setups for its rebuild, as `mark_model_settings_of` does; True
    if one was."""
    held = {owner_id: counted}
    return bool(
        await mark_model_settings_of(
            session, kind, held, why, changes, families=families, held_only=held_only
        )
    )


async def mark_model_settings_of(
    session: AsyncSession,
    kind: str,
    owners: Mapping[UUID, CountedBy | None],
    why: str = DATA,
    changes: Sequence[tuple[str, str, Iterable[str]]] = (),
    *,
    families: Collection[tuple[str, str]] | None = None,
    held_only: bool = False,
) -> set[UUID]:
    """Mark these owners' setups (those saving one of *families* or reading tasks live,
    and with a `CountedBy` only those its builder counts); returns the owners marked."""
    setup = SETUP_KINDS.get(kind)
    # A board kind with no settings owner column holds no model setups.
    if setup is None or not owners:
        return set()
    column = setup.settings_column
    timing = DRAIN_BOARD_TIMING.get()
    with drain_board_lap("mark_select"):
        # A setup already storing a trial of the change is marked whoever builds it.
        # Review (#2716, owners may hold views of different changes) does not hold: the
        # callers pass views of one change, and `stored_on` reads only its shared jobs.
        counting = [o for o, counted in owners.items() if counted is not None]
        change = owners[counting[0]] if counting else None
        stored = (
            set()
            if change is None
            else set(
                await session.scalars(
                    sa.select(setup.table.settings_id).where(
                        getattr(setup.table, setup.owner_column)
                        == sa.any_(uuid_array(counting)),
                        await change.stored_on(session, setup.table),
                    )
                )
            )
        )
        rows = await session.execute(
            sa.select(
                LeaderboardModelSettings.id,
                LeaderboardModelSettings.definition,
                _setup_builder(),
                column,
            )
            .outerjoin(
                CustomBenchmark,
                CustomBenchmark.benchmark_id
                == LeaderboardModelSettings.custom_benchmark_id,
            )
            .where(column == sa.any_(uuid_array(owners)))
        )
        asked = []
        for settings_id, definition, builder, owner_id in rows:
            if timing is not None:
                timing.setup_rows += 1
            held = setup_families(definition)
            if families is not None and held is not None and not held & set(families):
                continue
            # A setup counts only the change's trials on the families it saved.
            counted = owners[owner_id]
            sees = counted if counted is None or held is None else counted.on(held)
            asked.append((settings_id, owner_id, sees, builder))
        # Review (#1830, batch these per-setup reads) applied: 30 owners each cost four
        # reads a drain (2026-11-23), so one read now answers every setup's builder.
        await CountedBy.read_all(session, [(sees, b) for _, _, sees, b in asked])
        ids: dict[UUID, UUID] = {}
        for settings_id, owner_id, sees, builder in asked:
            if sees is None or settings_id in stored or await sees(session, builder):
                ids[settings_id] = owner_id
        if held_only and ids:
            # A score mark holds a setup's board, never its row (`mark_setups`).
            boards = await session.execute(
                sa.select(setup.table.settings_id, setup.table.board_id).where(
                    setup.table.settings_id == sa.any_(uuid_array(ids))
                )
            )
            pairs = boards.tuples().all()
            marks = await marks_of(session, [board for _, board in pairs])
            scored = {s for s, b in pairs if b in marks and marks[b][1] == SCORE}
            ids = {s: owner for s, owner in ids.items() if s in scored}
    if ids:
        with drain_board_lap("mark_write"):
            await mark_setups(session, kind, list(ids), why, changes)
    return set(ids.values())


async def _stamp_built(
    sessions: async_sessionmaker[AsyncSession],
    settings_id: UUID,
    stamp: datetime,
    left: bool,
) -> None:
    """Stamp a setup built, in a transaction that holds only its row, and ask its
    listing's refresh; it stays dirty when a mark is *left* or its row moved."""
    from ge_api.services.public_benchmarks import ask_setup_listing

    row = LeaderboardModelSettings
    values: dict[str, Any] = {"computed_at": sa.func.now()}
    if left:
        values |= {"dirty": True, "updated_at": sa.func.clock_timestamp()}
    else:
        values["dirty"] = sa.case(
            (row.updated_at == stamp, sa.false()), else_=row.dirty
        )
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(row).where(row.id == settings_id).values(**values)
        )
        await ask_setup_listing(session, settings_id, final=not left)


async def setup_definition_digest(
    session: AsyncSession, settings_id: UUID
) -> str | None:
    """The canonical digest of a saved setup's task definition and ordered groups."""
    rows = (
        await session.execute(
            sa.select(
                LeaderboardModelSettings.definition,
                LeaderboardModelGroup.definition,
            )
            .outerjoin(
                LeaderboardModelGroup,
                LeaderboardModelGroup.settings_id == LeaderboardModelSettings.id,
            )
            .where(LeaderboardModelSettings.id == settings_id)
            .order_by(LeaderboardModelGroup.position)
        )
    ).all()
    if not rows:
        return None
    groups = [
        LeaderboardModelGroupDefinition.model_validate(group).model_dump(mode="json")
        for _, group in rows
        if group is not None
    ]
    return canonical_run_group_digest({**rows[0][0], "groups": groups})


@dataclass(frozen=True)
class SetupBuildSnapshot:
    """A setup's pre-compute stamps, stored page digest and definition digest."""

    kind: str
    definition_digest: str | None
    settings_computed_at: datetime | None
    board_computed_at: datetime | None
    page_digest: str | None


async def read_setup_build_snapshot(
    session: AsyncSession, settings_row: LeaderboardModelSettings
) -> SetupBuildSnapshot:
    """Snapshot a setup's kind, `computed_at` stamps and stored page md5."""
    kind = setup_kind(settings_row)
    table = SETUP_KINDS[kind].table
    board_row = (
        await session.execute(
            sa.select(
                table.computed_at,
                sa.func.md5(sa.cast(table.page, sa.Text)),
            ).where(table.settings_id == settings_row.id)
        )
    ).one_or_none()
    board_computed_at, page_digest = (
        (board_row[0], board_row[1]) if board_row is not None else (None, None)
    )
    return SetupBuildSnapshot(
        kind=kind,
        definition_digest=None,
        settings_computed_at=settings_row.computed_at,
        board_computed_at=board_computed_at,
        page_digest=page_digest,
    )


async def lock_and_verify_setup(
    session: AsyncSession,
    settings_id: UUID,
    snapshot: SetupBuildSnapshot,
) -> bool:
    """Take a setup's lock to store and verify its pre-compute snapshot."""
    with pass_lap("setup_wait"):
        await lock_setup(session, settings_id)
    if snapshot.definition_digest is None:
        return False
    # Read only `computed_at` so `settings.updated_at` in `session.identity_map`
    # stays at the pre-compute value `_stamp_built` compares against.
    settings_row = (
        await session.execute(
            sa.select(LeaderboardModelSettings.computed_at).where(
                LeaderboardModelSettings.id == settings_id
            )
        )
    ).one_or_none()
    if settings_row is None or settings_row[0] != snapshot.settings_computed_at:
        return False
    table = SETUP_KINDS[snapshot.kind].table
    board_row = (
        await session.execute(
            sa.select(
                table.computed_at,
                sa.func.md5(sa.cast(table.page, sa.Text)),
            ).where(table.settings_id == settings_id)
        )
    ).one_or_none()
    board_computed_at, page_digest = (
        (board_row[0], board_row[1]) if board_row is not None else (None, None)
    )
    if (board_computed_at, page_digest) != (
        snapshot.board_computed_at,
        snapshot.page_digest,
    ):
        return False
    return (
        await setup_definition_digest(session, settings_id)
        == snapshot.definition_digest
    )


async def rebuild_model_group_settings(
    sessions: async_sessionmaker[AsyncSession], kind: str, owner_id: UUID
) -> RebuildPass:
    """Store an owner's marked setups, each in its own commit, saying whether a mark
    arrived during it and whether a setup's build failed."""
    # Imported here, as it imports this module through `board_keys`.
    from ge_api.services.run_list_rows import answer_unkeyed_runs

    column, table = SETUP_KINDS[kind].settings_column, SETUP_KINDS[kind].table
    # Review finding (each creator's personal setup rebuilds per change) holds no load
    # today: personal setups are built as their creator by design, and production held
    # one setup, none personal, on 2026-11-01.
    owned = column == owner_id
    async with sessions() as session:
        seen = {
            settings_id: updated_at
            for settings_id, updated_at in (
                await session.execute(
                    sa.select(
                        LeaderboardModelSettings.id, LeaderboardModelSettings.updated_at
                    ).where(owned, LeaderboardModelSettings.dirty.is_(True))
                )
            ).all()
        }
    failed = False
    discarded: set[UUID] = set()
    for settings_id in sorted(seen):
        try:
            # Reads and compute hold no transaction, so a migration's lock never waits
            # on them; the short write below verifies the snapshot as it always did.
            async with reading(sessions)() as read:
                # A build's page and board both come from `model_group_context`'s one
                # read (populate_existing), and `stamp` below is that read's updated_at.
                settings = await read.scalar(
                    sa.select(LeaderboardModelSettings).where(
                        LeaderboardModelSettings.id == settings_id, owned
                    )
                )
                if settings is None or not settings.dirty:
                    continue
                pass_count("setups")
                held = table.settings_id == settings_id
                boards = list(await read.scalars(sa.select(table.board_id).where(held)))
                # Read before the build: a mark set while it runs moves the digest.
                marks = await marks_of(read, boards)
                pass_marks(marks)
                token = SCORED.set(await scored_changes(read, boards))
                kept: set[UUID] = set()
                holding = HELD.set(kept)
                covered: set[UUID] = set()
                covering = COVERED.set(covered)
                try:
                    store = await build_model_group_settings(read, settings)
                finally:
                    COVERED.reset(covering)
                    HELD.reset(holding)
                    SCORED.reset(token)
                stamp = settings.updated_at
            await answer_unkeyed_runs(sessions, covered)
            async with sessions() as session, session.begin():
                if await store(session) is False:
                    discarded.add(settings_id)
                    continue
                # A held board keeps its mark and is not left over: its setup is built.
                left = [
                    board
                    for board, (digest, _why) in marks.items()
                    if board not in kept
                    and not await clear_mark(session, board, digest)
                ]
                for board in kept & marks.keys():
                    await hold_mark(session, board, marks[board][0])
            await _stamp_built(sessions, settings_id, stamp, bool(left))
        except Exception as exc:
            logger.warning(
                "model group rebuild failed kind=%s owner=%s settings=%s "
                "type=%s error=%s",
                kind,
                owner_id,
                settings_id,
                type(exc).__name__,
                exc,
            )
            failed = True
    async with sessions() as session:
        pending = await session.execute(
            sa.select(
                LeaderboardModelSettings.id, LeaderboardModelSettings.updated_at
            ).where(owned, LeaderboardModelSettings.dirty.is_(True))
        )
        again = any(
            settings_id in discarded or updated != seen.get(settings_id)
            for settings_id, updated in pending
        )
    return RebuildPass(again, failed)


async def marked_model_group_owners(session: AsyncSession) -> set[tuple[str, UUID]]:
    """Discover marked model setups even when their owner has no Standard board."""
    owners: set[tuple[str, UUID]] = set()
    for kind, setup in SETUP_KINDS.items():
        column = setup.settings_column
        found = await session.scalars(
            sa.select(column).where(
                column.is_not(None), LeaderboardModelSettings.dirty.is_(True)
            )
        )
        owners |= {(kind, cast(UUID, owner_id)) for owner_id in found}
    return owners


async def backfill_model_setups(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Mark, once, each setup holding a group, never built and with no stored row (saved
    before setups were stored); the score worker's start runs it. Returns how many."""
    try:
        return await _mark_unstored_setups(sessions)
    except Exception as exc:
        logger.warning(
            "model setup backfill failed type=%s error=%s", type(exc).__name__, exc
        )
        # No read marks these setups any more, so a failed backfill tries again.
        retry_beside(
            partial(_mark_unstored_setups, sessions),
            "model setup backfill",
            "model setup backfill",
        )
        return 0


async def _mark_unstored_setups(sessions: async_sessionmaker[AsyncSession]) -> int:
    """The backfill's one commit: mark each unstored setup and ask for its owner's pass;
    raises on failure. Returns how many it marked."""
    from ge_api.services.analyze_rebuild import request_rebuilds

    async with sessions() as session, session.begin():
        done = 0
        for kind, setup in SETUP_KINDS.items():
            column, table = setup.settings_column, setup.table
            unstored = (
                await session.execute(
                    sa.select(LeaderboardModelSettings.id, column).where(
                        column.is_not(None),
                        # A build that stored nothing set it; a change marks that.
                        LeaderboardModelSettings.computed_at.is_(None),
                        sa.exists().where(
                            LeaderboardModelGroup.settings_id
                            == LeaderboardModelSettings.id
                        ),
                        ~sa.exists().where(
                            table.settings_id == LeaderboardModelSettings.id
                        ),
                    )
                )
            ).all()
            if unstored:
                await mark_setups(session, kind, [i for i, _ in unstored])
                owners = sorted({cast(UUID, o) for _, o in unstored})
                request_rebuilds(
                    session, [(kind, o) for o in owners], cause="setup_backfill"
                )
            done += len(unstored)
    return done
