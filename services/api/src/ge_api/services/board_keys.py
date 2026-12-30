"""Each Analyze board's stored keys: an account reads a board's parts through Zero when
`users.permissions` holds one, the rule `zero_readable_boards` answers per viewer."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    AnalyzeBoardGrant,
    AnalyzeBoardKey,
    AnalyzeBoardPart,
    AnalyzeBoardState,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    AnalyzePageKey,
    AnalyzePageKeyAsk,
    CustomBenchmark,
    LeaderboardGroup,
    LeaderboardModelSettings,
    PublicAnalyzeAccess,
    PublicAnalyzeAsk,
    PublicAnalyzeBoard,
    PublicAnalyzeInput,
    PublicAnalyzeState,
    Trial,
    User,
)
from ge_api.services import analyze_stats
from ge_api.services.analyze_stats import BOARD_OWNERS, zero_readable_boards
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.authorized_analyze_grants import (
    authorized_answers,
    clamp_grant_waits,
    evaluate_audience_board,
    is_default_group,
    persist_authorized_grants,
    seed_missing_authorized_asks,
)
from ge_api.services.lock_order import lock_keys
from ge_api.services.page_keys import (
    asked_boards,
    benchmark_page_boards,
    drop_page_keys,
    run_benchmarks,
    store_page_keys,
)
from ge_api.services.public_analyze_inputs import board_inputs
from ge_api.services.public_benchmark_rounds import (
    drain_public_round_asks,
    seed_missing_round_asks,
)
from ge_api.services.reader_page_grants import (
    drain_reader_page_asks,
    lock_analyze_grants,
    seed_reader_page_asks,
)
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.task_access import public_benchmark
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_core.ports.identity import Principal, Role
from ge_core.process_logging import info_line

_grant_line = info_line(f"{__name__}.grants")
_pass_line = info_line(f"{__name__}.public_passes")

#: The board registry's stored tables: every kind's, then a custom benchmark's alone.
_BOARDS = tuple(table for owner in BOARD_OWNERS for table in owner.tables)
_BENCHMARK = next(owner.tables for owner in BOARD_OWNERS if owner.kind == "benchmark")
#: Those of them that also store a leaderboard page.
_PAGES = tuple(table for table in _BOARDS if hasattr(table, "page_trial_ids"))
#: The advisory lock every rule-read write of board keys holds until its commit.
_LOCK = "analyze-board-keys"
#: The worker wake a new page key ask sends, on the channel every live change uses.
PAGE_KEY_SUBJECT = "queue:analyze-page-keys"


def _stand_ins() -> tuple[tuple[Principal, str], ...]:
    """A contributor and an operator with no runs, each with the audience key it
    answers for; its id is new on every call, so no account holds one."""
    return (
        (
            Principal(user_id=f"stand-in:{uuid4()}", role=Role.CONTRIBUTOR),
            SIGNED_IN_KEY,
        ),
        (Principal(user_id=f"stand-in:{uuid4()}", role=Role.ADMIN), EVIDENCE_KEY),
    )


def _accounts() -> sa.Subquery:
    """Each stored board with the account it can be calculated for and its role: its
    benchmark's owner, or its dataset group's or model setup's creator."""
    owners = [
        sa.select(table.board_id, CustomBenchmark.owner_id.label("user_id")).join(
            CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id
        )
        for table in _BENCHMARK
    ]
    group = sa.and_(
        LeaderboardGroup.dataset_id == AnalyzeDatasetStats.dataset_id,
        LeaderboardGroup.group_id == AnalyzeDatasetStats.group_id,
    )
    setup = LeaderboardModelSettings.id == AnalyzeDatasetModelStats.settings_id
    paired = sa.union(
        *owners,
        sa.select(AnalyzeDatasetStats.board_id, LeaderboardGroup.created_by).join(
            LeaderboardGroup, group
        ),
        sa.select(
            AnalyzeDatasetModelStats.board_id, LeaderboardModelSettings.created_by
        ).join(LeaderboardModelSettings, setup),
    ).subquery("paired")
    return (
        sa.select(paired.c.board_id, User.user_id, User.role)
        .join(User, User.user_id == paired.c.user_id)
        .subquery("accounts")
    )


async def lock_board_keys(session: AsyncSession) -> None:
    """Take the one lock every board key write holds from before it lists its boards
    to its commit, so the write that commits last read the boards and the rule last."""
    await lock_keys(session, [_LOCK], extended=False)


async def board_keys(
    session: AsyncSession, board_ids: Collection[UUID]
) -> set[tuple[UUID, str]]:
    """Each key a board of *board_ids* carries: the audience key of each stand-in the
    rule serves it to, and its own account's key when the rule serves that account."""
    ids = list(board_ids)
    # A stand-in holds no run, so a board the rule serves it goes to its whole audience.
    # Review finding (a covered trial's submitter the rule also serves gets no key)
    # stands: a key names an audience or the board's own account, and any other
    # account the rule serves reads REST, where `replicated` is false.
    readers: list[tuple[Principal, str, list[UUID]]] = [
        (principal, key, ids) for principal, key in _stand_ins()
    ]
    own: dict[tuple[str, Role], list[UUID]] = {}
    accounts = _accounts()
    named = accounts.c.board_id == sa.any_(uuid_array(ids))
    for board_id, user_id, role in await session.execute(
        sa.select(accounts).where(named)
    ):
        own.setdefault((user_id, role), []).append(board_id)
    readers += [
        (Principal(user_id=user_id, role=role), f"user:{user_id}", boards)
        for (user_id, role), boards in own.items()
    ]
    # Review finding (one rule call per owner, in turn, under the start pass's lock)
    # shown invalid, as no slower pass has been measured: the whole pass over
    # production's 27 boards, every reader's call together, took 1.7 to 2.3 s on
    # 2026-11-30 (#3005), once a worker start.
    return {
        (board_id, key)
        for principal, key, boards in readers
        for board_id in await zero_readable_boards(session, principal, boards)
    }


def _state_row(
    row: AnalyzeGroupStats | AnalyzeModelStats,
    benchmark_id: UUID,
    *,
    is_default: bool,
    waiting: bool,
) -> PublicAnalyzeState:
    """Build one non-grant outcome row for a live public main board."""
    group = row if isinstance(row, AnalyzeGroupStats) else None
    setup = row.settings_id if isinstance(row, AnalyzeModelStats) else None
    return PublicAnalyzeState(
        board_id=row.board_id,
        key=SIGNED_IN_KEY,
        benchmark_id=benchmark_id,
        settings_id=setup,
        group_id=group.group_id if group else None,
        partition_id=group.partition_id if group else None,
        is_default=is_default,
        waiting=waiting,
    )


async def public_answers(
    session: AsyncSession, board_ids: Collection[UUID]
) -> tuple[list[PublicAnalyzeBoard], list[PublicAnalyzeState]]:
    """Compute each shared answer or non-grant outcome with no personal rights."""
    viewer = next(p for p, key in _stand_ins() if key == SIGNED_IN_KEY)
    answers: list[PublicAnalyzeBoard] = []
    outcomes: list[PublicAnalyzeState] = []
    defaults: dict[tuple[UUID, UUID], UUID | None] = {}
    for table in (AnalyzeGroupStats, AnalyzeModelStats):
        query = (
            sa.select(table, CustomBenchmark)
            .join(CustomBenchmark, CustomBenchmark.benchmark_id == table.benchmark_id)
            .where(table.board_id == sa.any_(uuid_array(board_ids)), public_benchmark())
        )
        for row, benchmark in await session.execute(query):
            group = row if isinstance(row, AnalyzeGroupStats) else None
            setup = row.settings_id if isinstance(row, AnalyzeModelStats) else None
            default = (
                await is_default_group(session, benchmark, group, defaults)
                if group
                else False
            )
            checked, waiting = await evaluate_audience_board(
                session, viewer, benchmark, row, group, setup
            )
            if checked is None:
                outcomes.append(
                    _state_row(
                        row,
                        benchmark.benchmark_id,
                        is_default=default,
                        waiting=waiting,
                    )
                )
                continue
            main, judge, _, _ = checked
            answers.append(
                PublicAnalyzeBoard(
                    board_id=main.board_id,
                    key=SIGNED_IN_KEY,
                    benchmark_id=benchmark.benchmark_id,
                    settings_id=setup,
                    group_id=group.group_id if group else None,
                    partition_id=group.partition_id if group else None,
                    is_default=default,
                    computed_at=main.computed_at,
                    judge_board_id=judge.board_id if judge else None,
                    judge_computed_at=judge.computed_at if judge else None,
                    status=await analyze_stats._status(session, viewer, *checked),
                )
            )
    return answers, outcomes


def _versions(board_ids: Collection[UUID]) -> sa.CompoundSelect[Any]:
    """The document versions that may be served for each current main board: a group's
    with its judge, and each board's alone, as a judge not every reader may read is."""
    group, judge, model = AnalyzeGroupStats, AnalyzeJudgeStats, AnalyzeModelStats
    ds_group, ds_judge, ds_model = (
        AnalyzeDatasetStats,
        AnalyzeDatasetJudgeStats,
        AnalyzeDatasetModelStats,
    )
    named = sa.any_(uuid_array(board_ids))
    return sa.union_all(
        sa.select(group.board_id, group.computed_at, judge.board_id, judge.computed_at)
        .join(judge, judge.benchmark_id == group.benchmark_id)
        .where(group.board_id == named),
        sa.select(
            ds_group.board_id,
            ds_group.computed_at,
            ds_judge.board_id,
            ds_judge.computed_at,
        )
        .join(ds_judge, ds_judge.dataset_id == ds_group.dataset_id)
        .where(ds_group.board_id == named),
        # A judge stored since the answer was read moves the board's `access`, so an
        # answer without one needs no other check that it is still current.
        *(
            sa.select(main.board_id, main.computed_at, sa.null(), sa.null()).where(
                main.board_id == named
            )
            for main in (group, model, ds_group, ds_model)
        ),
    )


async def _replace_public(
    session: AsyncSession, table: Any, rows: list[dict[str, Any]]
) -> None:
    """Write only changed answers or private input lists, keyed by main board."""
    if not rows:
        return
    put = insert(table.__table__)
    changed = {name: put.excluded[name] for name in rows[0] if name != "board_id"}
    await session.execute(
        put.on_conflict_do_update(
            index_elements=[table.board_id],
            set_=changed,
            where=sa.or_(
                *(getattr(table, k).is_distinct_from(v) for k, v in changed.items())
            ),
        ),
        rows,
    )


async def drain_public_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Prepare answers outside the pass-five lock, then publish each one no change has
    taken away since; an ask a newer change moved stays for the next pass."""
    ask, watch, state = PublicAnalyzeAsk, PublicAnalyzeInput, PublicAnalyzeState
    moves = PublicAnalyzeAccess
    started = perf_counter()
    async with factory.begin() as session:
        await session.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        snapshot = await session.execute(
            sa.select(
                ask.board_id,
                ask.generation,
                moves.access,
                sa.func.array_agg(watch.source_id).filter(watch.source_id.is_not(None)),
            )
            .outerjoin(moves, moves.board_id == ask.board_id)
            .outerjoin(watch, watch.board_id == ask.board_id)
            .group_by(ask.board_id, ask.generation, moves.access)
        )
        seen: dict[UUID, set[UUID]] = {}
        generations: dict[UUID, int] = {}
        accesses: dict[UUID, int | None] = {}
        for b, generation, access, ids in snapshot:
            seen[b] = set(ids or ())
            generations[b], accesses[b] = generation, access
        if not seen:
            return False, False
        inputs, grant_watched = await board_inputs(session, seen.keys())
        # A newly linked input could have changed before we knew to watch it.
        # Register it first and let the resulting ask read a fresh snapshot.
        expand = {b for b, ids in inputs.items() if ids - seen[b]}
        eligible = inputs.keys() - expand
        answers, outcomes = (
            await public_answers(session, eligible) if eligible else ([], [])
        )
        public_granted = {answer.board_id for answer in answers}
        grant_eligible = (eligible & grant_watched) - public_granted
        grants, grant_states = (
            await authorized_answers(session, grant_eligible)
            if grant_eligible
            else ([], [])
        )
        # A live public board whose proof just failed registers owner/org watches next.
        needs_grant_watches = {
            item.board_id
            for item in outcomes
            if not item.waiting and item.board_id not in grant_watched
        }

    async with factory.begin() as writer:
        await lock_analyze_grants(writer)
        rows = await writer.execute(
            sa.select(ask.board_id, ask.generation, moves.access)
            .outerjoin(moves, moves.board_id == ask.board_id)
            .where(ask.board_id == sa.any_(uuid_array(seen)))
        )
        current = {b: (generation, access) for b, generation, access in rows}
        valid = {b for b, (_, access) in current.items() if accesses[b] == access}
        # A newer change that left access alone keeps its ask, worked on the next pass.
        latest = {b for b in valid if current[b][0] == generations[b]}
        moved = current.keys() - valid
        dropped = sum(answer.board_id in moved for answer in answers) + len(
            {grant.board_id for grant in grants if grant.board_id in moved}
        )
        # Review finding (a board put off that also lost access is not `dropped`) shown
        # invalid: its answer was never worked out, and `dropped` counts answers.
        put_off = len(expand)
        if not valid:
            _log_pass(started, 0, dropped, put_off)
            return False, False
        versions = set(await writer.execute(_versions(valid)))
        wanted: dict[UUID, dict[str, Any]] = {}
        for answer in answers:
            b = answer.board_id
            if (
                b,
                answer.computed_at,
                answer.judge_board_id,
                answer.judge_computed_at,
            ) not in versions:
                valid.discard(b)
            elif b in valid:
                wanted[b] = {
                    c.name: getattr(answer, c.name)
                    for c in PublicAnalyzeBoard.__table__.columns
                }
        for grant in grants:
            b = grant.board_id
            if (
                b,
                grant.computed_at,
                grant.judge_board_id,
                grant.judge_computed_at,
            ) not in versions:
                valid.discard(b)
        wanted = {b: row for b, row in wanted.items() if b in valid}
        expand &= valid
        done = valid - expand
        reask_grants = needs_grant_watches & done
        grant_done = done - reask_grants
        wanted_grants: dict[tuple[UUID, str], dict[str, Any]] = {
            (grant.board_id, grant.key): {
                c.name: getattr(grant, c.name)
                for c in AnalyzeBoardGrant.__table__.columns
            }
            for grant in grants
            if grant.board_id in grant_done and grant.board_id not in wanted
        }
        wanted_states = {
            item.board_id: {
                c.name: getattr(item, c.name)
                for c in PublicAnalyzeState.__table__.columns
            }
            for item in outcomes
            if item.board_id in done and item.board_id not in wanted
        }
        wanted_grant_states: dict[tuple[UUID, str], dict[str, Any]] = {
            (item.board_id, item.key): {
                c.name: getattr(item, c.name)
                for c in AnalyzeBoardState.__table__.columns
            }
            for item in grant_states
            if item.board_id in grant_done
            and item.board_id not in wanted
            and (item.board_id, item.key) not in wanted_grants
        }
        # Lost access takes the grant and any waiting outcome. A page keeps its charts
        # through a wait, so a board left with neither is refused, not left waiting.
        if waits := {b for b, row in wanted_states.items() if row["waiting"]}:
            named = uuid_array(waits)
            standing = sa.union_all(
                sa.select(PublicAnalyzeBoard.board_id).where(
                    PublicAnalyzeBoard.board_id == sa.any_(named)
                ),
                sa.select(state.board_id).where(
                    state.board_id == sa.any_(named), state.waiting
                ),
            )
            waits &= {b for (b,) in await writer.execute(standing)}
            for b, row in wanted_states.items():
                row["waiting"] = b in waits
        grant_waits = await clamp_grant_waits(writer, wanted_grant_states)
        if removed := (done & latest) - inputs.keys():
            await writer.execute(
                sa.delete(watch).where(watch.board_id == sa.any_(uuid_array(removed)))
            )
        # What an answer covered stays watched while a page may keep its charts through
        # a wait, or a slower worker may still hold it for an ask that stays.
        grant_wait_boards = {b for b, _ in grant_waits}
        keep = expand | waits | grant_wait_boards | reask_grants | (valid - latest)
        added: list[tuple[UUID, UUID]] = []
        unwatched: list[tuple[UUID, UUID]] = []
        for b in valid & inputs.keys():
            previous = seen[b]
            ids = inputs[b] | previous if b in keep else inputs[b]
            added.extend((source_id, b) for source_id in sorted(ids - previous))
            unwatched.extend((source_id, b) for source_id in sorted(previous - ids))
        if unwatched:
            pair = (watch.source_id, watch.board_id)
            gone_inputs = in_arrays(
                pair,
                uuid_array(source_id for source_id, _ in unwatched),
                uuid_array(board_id for _, board_id in unwatched),
            )
            await writer.execute(sa.delete(watch).where(gone_inputs))
        if added:
            pairs = sa.select(
                sa.func.unnest(uuid_array(source_id for source_id, _ in added)),
                sa.func.unnest(uuid_array(board_id for _, board_id in added)),
            )
            await writer.execute(
                insert(watch)
                .from_select(["source_id", "board_id"], pairs)
                .on_conflict_do_nothing()
            )
        if reasked := expand | reask_grants:
            await writer.execute(
                sa.update(ask)
                .where(ask.board_id == sa.any_(uuid_array(reasked)))
                .values(generation=sa.text("DEFAULT"))
            )
        if gone := done - wanted.keys():
            await writer.execute(
                sa.delete(PublicAnalyzeBoard).where(
                    PublicAnalyzeBoard.board_id == sa.any_(uuid_array(gone))
                )
            )
        granted = sa.select(PublicAnalyzeBoard.board_id).where(
            PublicAnalyzeBoard.board_id == sa.any_(uuid_array(wanted))
        )
        kept = {b for (b,) in await writer.execute(granted)} if wanted else set()
        await _replace_public(writer, PublicAnalyzeBoard, list(wanted.values()))
        if stale_states := done - wanted_states.keys():
            await writer.execute(
                sa.delete(state).where(
                    state.board_id == sa.any_(uuid_array(stale_states))
                )
            )
        await _replace_public(writer, state, list(wanted_states.values()))
        kept_grant_boards = await persist_authorized_grants(
            writer, grant_done, wanted_grants, wanted_grant_states
        )
        if served := grant_done & latest:
            await writer.execute(
                sa.delete(ask).where(ask.board_id == sa.any_(uuid_array(served)))
            )
    wanted_grant_boards = {b for b, _ in wanted_grants}
    if opened := (wanted.keys() - kept) | (wanted_grant_boards - kept_grant_boards):
        _grant_line.info("public Analyze grants added boards=%d", len(opened))
    _log_pass(started, len(wanted) + len(wanted_grant_boards), dropped, put_off)
    return bool(valid), False


def _log_pass(started: float, stored: int, dropped: int, put_off: int) -> None:
    """Record a pass that had asks: its time, the answers it stored or dropped for a
    change that may take them away, and the boards an unwatched input put off."""
    _pass_line.info(
        "public Analyze pass ms=%d stored=%d dropped=%d put_off=%d",
        (perf_counter() - started) * 1000,
        stored,
        dropped,
        put_off,
    )


async def _store(session: AsyncSession, board_ids: Collection[UUID]) -> None:
    """Make the stored keys of *board_ids* the rule's, writing only the rows that
    differ, so Zero sees no write for a key that stays; the caller holds the lock."""
    if not board_ids:
        return
    paired = (AnalyzeBoardKey.board_id, AnalyzeBoardKey.key)
    named = AnalyzeBoardKey.board_id == sa.any_(uuid_array(list(board_ids)))
    held = {
        (board_id, key)
        for board_id, key in await session.execute(sa.select(*paired).where(named))
    }
    want = await board_keys(session, board_ids)
    if gone := sorted(held - want):
        dropped = in_arrays(
            paired,
            uuid_array(board_id for board_id, _ in gone),
            text_array(key for _, key in gone),
        )
        await session.execute(sa.delete(AnalyzeBoardKey).where(dropped))
    if missing := sorted(want - held):
        await session.execute(
            insert(AnalyzeBoardKey).on_conflict_do_nothing(),
            [{"board_id": board_id, "key": key} for board_id, key in missing],
        )
    # A board's stored pages are keyed by every write that keys the board.
    await store_page_keys(session, board_ids)


async def store_board_page_keys(
    session: AsyncSession, board_ids: Collection[UUID]
) -> None:
    """Make the stored page keys of *board_ids* the calculated ones under the key lock,
    asking the board rule nothing: only what a page key reads changed."""
    if not board_ids:
        return
    await lock_board_keys(session)
    await store_page_keys(session, board_ids)


async def drain_page_key_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Ask the page rule again for every ask's boards under the key lock and delete the
    asks read, in one commit; returns whether any was found and raises on failure."""
    ask = AnalyzePageKeyAsk
    async with factory() as session, session.begin():
        asks = (await session.execute(sa.select(ask))).scalars().all()
        if not asks:
            return False, False
        # Locked once an ask is read: a key write in flight when that ask committed has
        # committed too, so the boards listed next include the page that write stored.
        await lock_board_keys(session)
        boards = {row.board_id for row in asks if row.board_id}
        benchmarks = {row.benchmark_id for row in asks if row.benchmark_id}
        tasks = {row.task_id for row in asks if row.task_id}
        listed = await session.scalars(asked_boards(boards, benchmarks, tasks))
        await store_page_keys(session, set(listed))
        # An account's changed list moves its own key on its boards and on their pages.
        accounts = sorted({row.user_id for row in asks if row.user_id})
        await store_account_board_keys(session, *accounts)
        served = sa.literal([row.ask_id for row in asks], sa.ARRAY(sa.BigInteger))
        await session.execute(
            sa.delete(AnalyzePageKeyAsk).where(
                AnalyzePageKeyAsk.ask_id == sa.any_(served)
            )
        )
    return True, False


async def _nothing_stale() -> None:
    """Write no asks at worker start: each outstanding ask is already a row."""


async def _page_key_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve each page key ask as it commits (`serve_asks`), with no gap after it."""

    # Review finding shown invalid (2026-11-30): a named callback, not a lambda, because
    # an earlier review asked this one for the docstring Code rule 2 requires.
    async def drain() -> tuple[bool, bool]:
        """One pass over the asks waiting now."""
        return await drain_page_key_asks(factory)

    queue = AskQueue("page key ask", PAGE_KEY_SUBJECT, _nothing_stale, drain)
    await serve_asks(queue, stop)


async def _public_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Drain public and authorized board changes on the existing page wake."""

    async def start() -> None:
        """Seed live custom boards missing public grants and authorized outcomes."""
        await seed_missing_authorized_asks(factory)

    async def drain() -> tuple[bool, bool]:
        """Process the public requests visible at the wake."""
        return await drain_public_asks(factory)

    await serve_asks(AskQueue("public Analyze", PAGE_KEY_SUBJECT, start, drain), stop)


async def _public_round_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve Run scores independently on the same page-key wake."""

    async def start() -> None:
        """Recover stored pages left without a grant by the previous worker."""
        await seed_missing_round_asks(factory)

    async def drain() -> tuple[bool, bool]:
        """Handle the outstanding rounds requests."""
        return await drain_public_round_asks(factory)

    await serve_asks(AskQueue("public rounds", PAGE_KEY_SUBJECT, start, drain), stop)


async def page_key_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve page keys, Analyze, Run scores and reader grants independently."""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_page_key_asks(factory, stop))
        tasks.create_task(_public_asks(factory, stop))
        tasks.create_task(_public_round_asks(factory, stop))
        tasks.create_task(_reader_page_asks(factory, stop))


async def _reader_page_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Recover and serve stored reader grants on the existing page-key wake."""

    async def start() -> None:
        """Recover previously stored reader pages that have no grant."""
        await seed_reader_page_asks(factory)

    async def drain() -> tuple[bool, bool]:
        """Answer the reader asks waiting on this wake."""
        return await drain_reader_page_asks(factory)

    await serve_asks(
        AskQueue("reader page grants", PAGE_KEY_SUBJECT, start, drain), stop
    )


async def store_run_page_keys(
    session: AsyncSession, group_ids: Collection[UUID], moved: Collection[UUID]
) -> None:
    """Key again the pages of each benchmark a group pass over *group_ids* touched: one
    with a *moved* run, whose keys changed, or a run its owner does not see."""
    if not group_ids and not moved:
        return
    # Read under the caller's group key lock, so the lock below is taken only by a pass
    # with pages to key, and the boards are listed once it is held.
    benchmarks = set(await session.scalars(run_benchmarks(group_ids, moved)))
    if not benchmarks:
        return
    await lock_board_keys(session)
    boards = await session.scalars(benchmark_page_boards(benchmarks))
    await store_page_keys(session, set(boards))


async def store_board_keys(
    session: AsyncSession, board_ids: Collection[UUID] | None = None
) -> None:
    """Make the stored keys of *board_ids*, every stored board's when None, the rule's,
    under the key lock."""
    await lock_board_keys(session)
    if board_ids is None:
        every = sa.union(
            sa.select(AnalyzeBoardPart.board_id), sa.select(AnalyzeBoardKey.board_id)
        )
        board_ids = set(await session.scalars(every))
        # A stored page whose board holds no part is keyed too.
        paged = sa.union(
            sa.select(AnalyzePageKey.board_id),
            *(sa.select(table.board_id) for table in _PAGES),
        )
        await store_page_keys(session, set(await session.scalars(paged)) - board_ids)
    await _store(session, board_ids)


async def _covering(session: AsyncSession, trial_ids: Collection[UUID]) -> set[UUID]:
    """The stored boards covering one of *trial_ids*, from every registry table, a
    page's evidence trials included; the caller holds the key lock."""
    moved = uuid_array(list(trial_ids))
    covering = sa.union(
        *(
            sa.select(table.board_id).where(table.trial_ids.overlap(moved))
            for table in _BOARDS
        ),
        # A page's keys read every trial its evidence carries, counted or not.
        *(
            sa.select(table.board_id).where(table.page_trial_ids.overlap(moved))
            for table in _PAGES
        ),
    )
    return set(await session.scalars(covering))


async def store_covering_board_keys(
    session: AsyncSession, trial_ids: Collection[UUID]
) -> None:
    """Ask the rule again for each stored board covering one of *trial_ids*, which a
    pass names when a trial's keys changed and so may its board's readers."""
    if not trial_ids:
        return
    # Locked before the boards are listed: a build still storing one holds the lock,
    # and its board is read here once that build has committed.
    await lock_board_keys(session)
    await _store(session, await _covering(session, trial_ids))


def _benchmark_boards(benchmark_id: UUID) -> sa.CompoundSelect:
    """The stored boards of a custom benchmark."""
    return sa.union(
        *(
            sa.select(table.board_id).where(table.benchmark_id == benchmark_id)
            for table in _BENCHMARK
        )
    )


async def drop_benchmark_board_keys(session: AsyncSession, benchmark_id: UUID) -> None:
    """Drop the keys of each stored board of a custom benchmark whose deletion starts:
    the rule serves none of them, and the caller's flag may not be flushed yet."""
    # No key lock: this commit goes on to lock runs a run pass key-shares while that
    # pass waits for the lock; `store_benchmark_board_keys` follows the commit.
    boards = _benchmark_boards(benchmark_id)
    await session.execute(
        sa.delete(AnalyzeBoardKey).where(AnalyzeBoardKey.board_id.in_(boards))
    )
    listed = set(await session.scalars(boards))
    await drop_page_keys(session, listed, benchmark_id=benchmark_id)


async def store_benchmark_board_keys(session: AsyncSession, benchmark_id: UUID) -> None:
    """Ask the rule again for each stored board of a custom benchmark once the commit
    that closed it is in: a write that read the rule before may land a key after."""
    await lock_board_keys(session)
    boards = await session.scalars(_benchmark_boards(benchmark_id))
    await _store(session, set(boards))


async def store_account_board_keys(session: AsyncSession, *user_ids: str) -> None:
    """Ask the rule again for each stored board whose own account is one of *user_ids*:
    the rule reads an account's role and keys, which the caller changed and flushed."""
    if not user_ids:
        return
    await lock_board_keys(session)
    accounts = _accounts()
    named = accounts.c.user_id == sa.any_(text_array(user_ids))
    boards = sa.select(accounts.c.board_id).where(named)
    await _store(session, set(await session.scalars(boards)))


async def store_job_board_keys(
    session: AsyncSession, job_ids: Collection[UUID]
) -> None:
    """Ask the rule again for each stored board covering a trial of *job_ids*."""
    await lock_board_keys(session)
    trials = sa.select(Trial.trial_id).where(
        Trial.job_id == sa.any_(uuid_array(list(job_ids)))
    )
    await _store(session, await _covering(session, set(await session.scalars(trials))))
