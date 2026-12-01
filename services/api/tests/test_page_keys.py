"""Each stored page's keys open it to no account `/sync/authorize` refused it."""

import asyncio
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _trial,
)
from run_group_summary_support import _migration
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyze_board_public import _dataset, _group, _round
from test_leaderboard_model_lifetime import _setup
from test_run_group_summary_consumer import WAKE_DEADLINE_SECONDS
from test_transaction_lock_order import _waits_on_a_lock

from ge_api.db.tables import (
    AnalyzeBoardKey,
    AnalyzeBoardPart,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    AnalyzePageKey,
    AnalyzePageKeyAsk,
    RunGroupSummaryAsk,
    User,
)
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmark,
    CustomBenchmarkShare,
    CustomBenchmarkTask,
)
from ge_api.db.tables.identity import Identity
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.routers import custom_benchmarks as benchmark_routes
from ge_api.services import ask_consumer, board_keys, sync_reads
from ge_api.services import identity_lifecycle as lifecycles
from ge_api.services import page_keys as keys
from ge_api.services import run_group_summaries as summaries
from ge_api.services.analyze_parts import (
    DATA,
    DEFINITION,
    SCORE,
    clear_mark,
    mark_boards,
    marks_of,
)
from ge_api.services.board_keys import (
    drain_page_key_asks,
    drop_benchmark_board_keys,
    lock_board_keys,
    store_benchmark_board_keys,
    store_board_keys,
    store_covering_board_keys,
)
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_api.services.run_group_keys import store_group_keys
from ge_api.services.run_group_summaries import refresh_group
from ge_api.services.run_visibility import EVIDENCE_KEY, OPEN_BENCHMARK_KEY
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.trial_keys import store_trial_keys
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_api.testing import (
    as_user,
    drain_group_asks,
    drain_score_queue,
    stored_setup,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility

#: The revision that creates `analyze_page_keys`, for its copy of the task drop.
MIGRATION = _migration(
    Path(__file__).parents[1] / "migrations/versions/20261130_analyze_page_keys.py"
)
#: The identity provider the deletion feed below reports for.
PROVIDER = "oidc:https://api.workos.com/:client_test"
#: That provider's deletion of the subject the owner's account is mapped to.
_DELETED = DeletionEvent.model_validate(
    {
        "id": "event_a",
        "event": "user.deleted",
        "created_at": "2026-09-05T00:00:00Z",
        "data": {"id": "user_owner"},
    }
)

#: A contributor, an operator and a second contributor, each with a stored list.
VIEWERS = (OWNER, ADMIN, STRANGER)
#: Each stored page table with the fields of the selection that names its row.
_SELECTIONS = (
    (AnalyzeGroupStats, sync_reads.PageSelection, {}),
    (AnalyzeDatasetStats, sync_reads.DatasetPageSelection, {}),
    (AnalyzeModelStats, sync_reads.ModelPageSelection, {"owner": "benchmark"}),
    (AnalyzeDatasetModelStats, sync_reads.ModelPageSelection, {"owner": "dataset"}),
)


async def _stored(session: AsyncSession) -> dict[UUID, tuple[UUID, object]]:
    """Every stored page by its id: its board and the selection that names it."""
    pages: dict[UUID, tuple[UUID, object]] = {}
    for table, selection, fixed in _SELECTIONS:
        fields = [name for name in selection.model_fields if hasattr(table, name)]
        rows = await session.execute(
            sa.select(
                table.page_id, table.board_id, *(getattr(table, f) for f in fields)
            )
            .where(table.page_id.is_not(None))
            .execution_options(populate_existing=True)
        )
        for page_id, board_id, *values in rows:
            named = dict(zip(fields, values, strict=True))
            pages[page_id] = (board_id, selection(**named, **fixed))
    return pages


async def _key_runs(session: AsyncSession) -> None:
    """Store every run group's and trial's keys, as the passes do after a launch."""
    await store_group_keys(session)
    await store_trial_keys(session)


async def _built(session: AsyncSession) -> dict[UUID, tuple[UUID, object]]:
    """The stored pages once every queued score is built and every run is keyed."""
    await drain_score_queue(session)
    await _key_runs(session)
    pages = await _stored(session)
    assert pages
    return pages


async def _carried(session: AsyncSession) -> set[tuple[UUID, str]]:
    """Each calculated key of every stored page, as (page, key)."""
    boards = {board for board, _selection in (await _stored(session)).values()}
    return {(page, key) for _board, page, key in await keys.page_keys(session, boards)}


async def _keyed(session: AsyncSession, user: str) -> set[UUID]:
    """The stored pages carrying a key of *user*'s stored list, Zero's match."""
    held = set(
        await session.scalar(sa.select(User.permissions).where(User.user_id == user))
    )
    return {page for page, key in await _carried(session) if key in held}


async def _ruled(session: AsyncSession, user: str) -> set[UUID]:
    """The stored pages `/sync/authorize` grants *user*, asked one page at a time."""
    granted: set[UUID] = set()
    for _board, selection in (await _stored(session)).values():
        body = sync_reads.SyncAuthorizationRequest(pages=[selection])
        answer = await sync_reads.authorize(session, user, body)
        granted |= {UUID(page["page_id"]) for page in (answer or {}).get("pages", ())}
    return granted


async def _share(session: AsyncSession, benchmark, user: str) -> None:
    """Share *benchmark* with *user*, whose stored list its trigger rewrites."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=user,
            can_edit=False,
            granted_by=OWNER,
        )
    )
    await session.flush()


async def _publish(session: AsyncSession, benchmark) -> None:
    """Publish *benchmark* as an operator's approval stores it."""
    benchmark.visibility = "public"
    benchmark.published_at, benchmark.published_by = datetime.now(UTC), ADMIN
    await session.flush()


async def test_a_private_benchmarks_page_opens_to_its_owner_sharees_and_operators(
    session, users
) -> None:
    """The owner, an operator and, once shared with, a second contributor each match
    a key exactly when the endpoint granted them the page."""
    benchmark, _tasks, _group_row = await _scored(session)
    pages = set(await _built(session))

    assert await _keyed(session, OWNER) == pages
    assert await _keyed(session, STRANGER) == set()
    for user in VIEWERS:
        assert await _keyed(session, user) == await _ruled(session, user)

    # The share moves the sharee's stored list alone: no page key is written.
    carried = await _carried(session)
    await _share(session, benchmark, STRANGER)
    assert await _carried(session) == carried
    assert await _keyed(session, STRANGER) == pages
    assert await _ruled(session, STRANGER) == pages


async def test_a_published_benchmarks_page_opens_to_every_account(
    session, users
) -> None:
    """Published, the page carries `bench:open`, the key every account that is not an
    operator holds; archived, it does not."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    pages = set(await _built(session))

    assert {key for _page, key in await _carried(session)} >= {OPEN_BENCHMARK_KEY}
    for user in VIEWERS:
        assert await _keyed(session, user) == pages == await _ruled(session, user)

    benchmark.archived_at = datetime.now(UTC)
    await session.flush()
    await _key_runs(session)
    assert OPEN_BENCHMARK_KEY not in {key for _page, key in await _carried(session)}
    assert await _keyed(session, STRANGER) <= await _ruled(session, STRANGER)


async def test_a_run_hidden_from_the_owner_leaves_the_page_to_the_owner_alone(
    session, users
) -> None:
    """A sharee's owner-only run is one the owner's page cannot count, so while it
    exists the page keeps its owner's key alone and nobody matches a wider one."""
    benchmark, tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    pages = set(await _built(session))
    assert await _keyed(session, STRANGER) == pages

    hidden = await _launch(session, benchmark, tasks, tasks)
    hidden.submitted_by, hidden.owner_only = STRANGER, True
    await _trial(session, hidden, tasks[0], submitted_by=STRANGER)
    await session.flush()
    await _key_runs(session)

    carried = await _carried(session)
    assert {key for _page, key in carried} == {f"user:{OWNER}"}
    for user in VIEWERS:
        assert await _keyed(session, user) <= await _ruled(session, user)


@pytest.mark.parametrize("why", [DEFINITION, DATA])
async def test_only_a_definition_mark_takes_a_pages_keys(session, users, why) -> None:
    """A page whose board's definition changed opens to nobody until its rebuild, as
    the endpoint refused it; a data mark leaves the page with its readers."""
    benchmark, _tasks, _group_row = await _scored(session)
    pages = await _built(session)
    boards = {board for board, _selection in pages.values()}

    await mark_boards(session, boards, why)

    served = set() if why == DEFINITION else set(pages)
    assert await _keyed(session, OWNER) == served == await _ruled(session, OWNER)


async def test_a_benchmark_being_deleted_opens_no_page(session, users) -> None:
    """Once a benchmark's deletion starts its pages carry no key, the owner's too."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _built(session)

    benchmark.deletion_started_at = datetime.now(UTC)
    await session.flush()

    assert await _carried(session) == set()
    assert await _ruled(session, OWNER) == set()


async def test_a_deactivated_account_matches_no_page(session, users) -> None:
    """An account that cannot sign in holds no key, so it matches no page, and its own
    benchmark's page opens to no other reader while its owner sees none of its runs."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    pages = set(await _built(session))
    assert await _keyed(session, STRANGER) == pages

    owner = await session.get(User, OWNER)
    owner.is_active = False
    await session.flush()

    assert await _keyed(session, OWNER) == set() == await _ruled(session, OWNER)
    assert await _carried(session) == set()
    assert await _ruled(session, STRANGER) == set()


async def test_a_dataset_page_opens_by_its_groups_audience(session, users) -> None:
    """A public group's page carries the signed-in and operator keys, a custom
    group's its creator's key alone, each as the endpoint granted it."""
    dataset, members, _families = await _dataset(session)
    public = await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator=ADMIN)
    await _round(session, members)
    pages = await _built(session)
    by_group = {selection.group_id: page for page, (_b, selection) in pages.items()}
    open_page, own_page = by_group[public], by_group[custom]

    carried = await _carried(session)
    assert {key for page, key in carried if page == open_page} == {
        SIGNED_IN_KEY,
        EVIDENCE_KEY,
    }
    assert {key for page, key in carried if page == own_page} == {f"user:{ADMIN}"}
    for user in VIEWERS:
        assert await _keyed(session, user) == await _ruled(session, user)
    assert await _keyed(session, STRANGER) == {open_page}


@pytest.mark.parametrize("audience", ["benchmark", "public", "custom"])
async def test_a_model_setups_page_opens_as_the_endpoint_granted_it(
    session, users, audience
) -> None:
    """A benchmark setup's page opens to its owner, sharees and operators, a public
    dataset setup's to every account, and a personal one's to its creator alone."""
    actor, context = await _setup(session, audience, evidence=audience != "custom")
    await _built(session)
    page = (await stored_setup(session, context.row)).page_id
    own = f"user:{OWNER if audience == 'benchmark' else actor.user_id}"
    wider = {
        "benchmark": {f"bench:{context.row.custom_benchmark_id}", EVIDENCE_KEY},
        "public": {SIGNED_IN_KEY, EVIDENCE_KEY},
        "custom": set(),
    }[audience]

    carried = {key for carrier, key in await _carried(session) if carrier == page}
    assert carried == ({own} | wider if audience != "public" else wider)
    for user in (*VIEWERS, actor.user_id):
        assert await _keyed(session, user) == await _ruled(session, user)
    assert page in await _keyed(session, actor.user_id)


async def _written(
    session: AsyncSession, board_ids: Collection[UUID]
) -> set[tuple[UUID, UUID, str]]:
    """Every stored page key of *board_ids*."""
    rows = await session.execute(
        sa.select(
            AnalyzePageKey.board_id, AnalyzePageKey.page_id, AnalyzePageKey.key
        ).where(AnalyzePageKey.board_id.in_(board_ids))
    )
    return set(rows.tuples())


async def test_storing_writes_the_calculated_keys_and_drops_an_old_page_version(
    session, users
) -> None:
    """A store leaves exactly the calculated rows: a key of a page version the row no
    longer holds goes, and a key the page lost goes with it."""
    benchmark, _tasks, _group_row = await _scored(session)
    pages = await _built(session)
    boards = {board for board, _selection in pages.values()}
    board = next(iter(boards))
    old = UUID(int=7)
    session.add_all(
        [
            AnalyzePageKey(board_id=board, page_id=old, key=f"user:{OWNER}"),
            AnalyzePageKey(board_id=board, page_id=next(iter(pages)), key="bench:gone"),
        ]
    )
    await session.flush()

    await keys.store_page_keys(session, boards)

    want = await keys.page_keys(session, boards)
    assert want
    assert await _written(session, boards) == want


async def _keyed_boards(session: AsyncSession) -> set[UUID]:
    """The boards of the stored pages, built, keyed and holding their stored keys."""
    boards = {board for board, _selection in (await _built(session)).values()}
    await store_board_keys(session, boards)
    assert await _written(session, boards)
    return boards


def _held(written: set[tuple[UUID, UUID, str]]) -> set[str]:
    """The keys among stored page key rows."""
    return {key for _board, _page, key in written}


async def test_a_board_key_write_stores_its_pages_keys(session, users) -> None:
    """A build stores a page before its runs are keyed, so the page takes its keys from
    the next write that asks the rule for its board."""
    await _scored(session)
    boards = {board for board, _selection in (await _built(session)).values()}

    await store_board_keys(session, boards)

    want = await keys.page_keys(session, boards)
    assert want
    assert await _written(session, boards) == want


async def test_worker_start_keys_a_page_whose_board_holds_no_part(
    session, users
) -> None:
    """A page stored with no board document has no part and no board key, and worker
    start still writes its keys."""
    await _scored(session)
    boards = await _keyed_boards(session)
    for table in (AnalyzeBoardPart, AnalyzeBoardKey, AnalyzePageKey):
        await session.execute(sa.delete(table).where(table.board_id.in_(boards)))

    await store_board_keys(session)

    want = await keys.page_keys(session, boards)
    assert want
    assert await _written(session, boards) == want


async def test_a_trial_only_a_pages_evidence_carries_has_the_page_asked(
    session, users
) -> None:
    """A page's evidence carries samples its board does not count; when such a trial's
    keys change, the pass that names the trial keys the page again."""
    await _scored(session)
    boards = await _keyed_boards(session)
    row = await session.scalar(
        sa.select(AnalyzeGroupStats).where(AnalyzeGroupStats.board_id.in_(boards))
    )
    uncounted = row.page_trial_ids[0]
    row.trial_ids = [trial for trial in row.trial_ids if trial != uncounted]
    await session.flush()
    await session.execute(sa.delete(AnalyzePageKey))

    await store_covering_board_keys(session, [uncounted])

    want = await keys.page_keys(session, {row.board_id})
    assert want
    assert await _written(session, {row.board_id}) == want


async def test_a_group_pass_that_moves_a_runs_keys_keys_its_benchmarks_pages(
    session, users
) -> None:
    """Publishing asks for the benchmark's runs; the pass that gives them `bench:open`
    gives it to the pages that read them, in the same commit."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _keyed_boards(session)
    assert OPEN_BENCHMARK_KEY not in _held(await _written(session, boards))

    await _publish(session, benchmark)
    await store_trial_keys(session)
    await drain_group_asks(session)

    written = await _written(session, boards)
    assert OPEN_BENCHMARK_KEY in _held(written)
    assert written == await keys.page_keys(session, boards)


async def test_a_pass_over_a_run_its_owner_cannot_see_narrows_the_page(
    session, users
) -> None:
    """A launch writes its group's keys in its own commit, so the pass after it moves
    none; a run hidden from the owner still takes the page back to the owner alone."""
    benchmark, tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    boards = await _keyed_boards(session)
    assert f"bench:{benchmark.benchmark_id}" in _held(await _written(session, boards))

    hidden = await _launch(session, benchmark, tasks, tasks)
    hidden.submitted_by, hidden.owner_only = STRANGER, True
    await session.flush()
    await store_group_keys(session, [hidden.group_id], created=True)
    assert await store_group_keys(session, [hidden.group_id]) == set()
    assert await refresh_group(session, hidden.group_id)

    assert _held(await _written(session, boards)) == {f"user:{OWNER}"}


async def test_a_definition_mark_drops_the_stored_keys_until_its_mark_clears(
    session, users
) -> None:
    """A data mark leaves the stored keys; a definition mark drops them in its commit,
    and the clear its rebuild makes once the new page is stored restores them."""
    await _scored(session)
    boards = await _keyed_boards(session)
    before = await _written(session, boards)

    await mark_boards(session, boards, DATA)
    assert await _written(session, boards) == before
    await mark_boards(session, boards, DEFINITION)
    assert await _written(session, boards) == set()

    for board, (digest, _why) in (await marks_of(session, sorted(boards))).items():
        assert await clear_mark(session, board, digest)
    assert await _written(session, boards) == before


async def test_a_definition_mark_turned_into_a_score_mark_restores_the_keys(
    session, users
) -> None:
    """Scores gathered under a definition mark outlive it as a score mark, which holds
    no key off the page: the clear that turns the mark keys the page again."""
    await _scored(session)
    boards = await _keyed_boards(session)
    before = await _written(session, boards)
    await mark_boards(session, boards, DEFINITION)
    await mark_boards(session, boards, SCORE, [("org", "task", ["digest"])])
    assert await _written(session, boards) == set()

    for board, (digest, _why) in (await marks_of(session, sorted(boards))).items():
        assert not await clear_mark(session, board, digest)

    assert await _written(session, boards) == before


@pytest.mark.parametrize("action", ["unpublish", "archive"])
async def test_closing_a_published_benchmark_takes_bench_open_in_its_commit(
    client, session, users, action
) -> None:
    """Unpublished or archived, a benchmark's pages lose `bench:open` with the change,
    before any pass; its owner's key stays, so the owner's page does not blank."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    boards = await _keyed_boards(session)
    assert OPEN_BENCHMARK_KEY in _held(await _written(session, boards))

    path = f"/custom-benchmarks/{benchmark.benchmark_id}/{action}"
    closed = await client.post(path, headers=as_user(ADMIN))

    assert closed.status_code == 200, closed.text
    held = _held(await _written(session, boards))
    assert OPEN_BENCHMARK_KEY not in held
    assert f"user:{OWNER}" in held


@pytest.mark.parametrize("action", ["unpublish", "archive"])
async def test_closing_a_published_benchmark_takes_bench_open_from_its_setup_page(
    client, session, users, action
) -> None:
    """A model setup's page is a page of the benchmark too: closed, it loses
    `bench:open` in the same commit as the group's page."""
    _actor, context = await _setup(session, "benchmark", evidence=True)
    benchmark = await session.get_one(CustomBenchmark, context.row.custom_benchmark_id)
    await _publish(session, benchmark)
    await _keyed_boards(session)
    setup = [(await stored_setup(session, context.row)).board_id]
    assert OPEN_BENCHMARK_KEY in _held(await _written(session, setup))

    path = f"/custom-benchmarks/{benchmark.benchmark_id}/{action}"
    closed = await client.post(path, headers=as_user(ADMIN))

    assert closed.status_code == 200, closed.text
    assert OPEN_BENCHMARK_KEY not in _held(await _written(session, setup))


async def test_starting_a_benchmarks_deletion_drops_its_pages_keys(
    session, users
) -> None:
    """A deletion's start drops the page keys with the board keys, and the write that
    follows its commit stores none while the benchmark is being deleted."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _keyed_boards(session)

    await drop_benchmark_board_keys(session, benchmark.benchmark_id)
    assert await _written(session, boards) == set()

    benchmark.deletion_started_at = datetime.now(UTC)
    await session.flush()
    await store_benchmark_board_keys(session, benchmark.benchmark_id)
    assert await _written(session, boards) == set()


async def test_an_unlocked_drop_leaves_a_row_another_write_holds(
    isolated_engine,
) -> None:
    """The drop a definition mark makes takes no key lock, so it must not wait for a
    row a locked write holds: it drops the free rows and leaves that one."""
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    board, page = uuid4(), uuid4()
    async with plain() as seed, seed.begin():
        seed.add_all(
            AnalyzePageKey(board_id=board, page_id=page, key=key)
            for key in ("user:held", "user:free")
        )
    async with plain() as holder, holder.begin():
        await holder.execute(
            sa.select(AnalyzePageKey.key)
            .where(AnalyzePageKey.board_id == board, AnalyzePageKey.key == "user:held")
            .with_for_update()
        )
        async with plain() as dropper, dropper.begin():
            await asyncio.wait_for(keys.drop_page_keys(dropper, [board]), 30)

    async with plain() as check:
        assert await _written(check, [board]) == {(board, page, "user:held")}


@pytest.mark.parametrize("action", ["unpublish", "archive"])
async def test_a_key_landed_after_a_close_is_taken_by_the_ask_the_close_stored(
    client, session, users, monkeypatch, action
) -> None:
    """A key write that read the benchmark public can land `bench:open` after the close
    dropped it; the close's commit stored an ask, whose locked pass takes it back."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    boards = await _keyed_boards(session)
    landed = [
        {"board_id": board, "page_id": page, "key": key}
        for board, page, key in await _written(session, boards)
        if key == OPEN_BENCHMARK_KEY
    ]
    assert landed
    read = benchmark_routes.owned_detail

    async def landing(db, principal, benchmark_id):
        """Land the stale rows after the close's drop, then read the benchmark back."""
        await db.execute(insert(AnalyzePageKey).on_conflict_do_nothing(), landed)
        return await read(db, principal, benchmark_id)

    monkeypatch.setattr(benchmark_routes, "owned_detail", landing)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/{action}"
    closed = await client.post(path, headers=as_user(ADMIN))

    assert closed.status_code == 200, closed.text
    assert OPEN_BENCHMARK_KEY in _held(await _written(session, boards))
    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)
    held = _held(await _written(session, boards))
    assert OPEN_BENCHMARK_KEY not in held
    assert f"user:{OWNER}" in held
    assert await drain_page_key_asks(worker_sessions(session)) == (False, False)


async def test_a_key_landed_after_a_tasks_drop_is_taken_by_the_ask_the_drop_stored(
    session, users
) -> None:
    """A key write that read a task's old keys can land a page key after the task's own
    drop; that drop stored an ask for the page's board, whose pass takes it back."""
    benchmark, tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    boards = await _keyed_boards(session)
    shared = f"bench:{benchmark.benchmark_id}"
    landed = [
        {"board_id": board, "page_id": page, "key": key}
        for board, page, key in await _written(session, boards)
        if key == shared
    ]
    assert landed
    tasks[0].visibility = TaskVisibility.PRIVATE
    tasks[0].generated_origin = GENERATED_ORIGIN_UNAPPROVED
    await session.flush()
    await session.execute(insert(AnalyzePageKey).on_conflict_do_nothing(), landed)

    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)

    written = await _written(session, boards)
    assert shared not in _held(written)
    assert written == await keys.page_keys(session, boards)
    assert not await session.scalar(sa.select(sa.func.count(AnalyzePageKeyAsk.ask_id)))


async def test_a_page_that_lists_a_task_only_after_its_drop_is_found_by_the_tasks_ask(
    session, users
) -> None:
    """A build can commit a page covering a task, keyed from its old keys, after the
    task's drop read the stored pages; the ask names the task, so its pass finds it."""
    benchmark, tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    boards = await _keyed_boards(session)
    shared = f"bench:{benchmark.benchmark_id}"
    landed = [
        {"board_id": board, "page_id": page, "key": key}
        for board, page, key in await _written(session, boards)
        if key == shared
    ]
    assert landed
    lost = tasks[0].task_id

    async def cover(change: str) -> None:
        """Take the task off every stored benchmark page (`remove`) or list it again."""
        for table in (AnalyzeGroupStats, AnalyzeModelStats):
            covered = getattr(sa.func, f"array_{change}")(table.task_ids, lost)
            await session.execute(sa.update(table).values(task_ids=covered))

    # No stored page lists the task when its drop's statement reads them.
    await cover("remove")
    tasks[0].visibility = TaskVisibility.PRIVATE
    tasks[0].generated_origin = GENERATED_ORIGIN_UNAPPROVED
    await session.flush()
    await cover("append")
    await session.execute(insert(AnalyzePageKey).on_conflict_do_nothing(), landed)

    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)

    written = await _written(session, boards)
    assert shared not in _held(written)
    assert written == await keys.page_keys(session, boards)
    assert not await session.scalar(sa.select(sa.func.count(AnalyzePageKeyAsk.ask_id)))


@pytest.mark.parametrize("action", ["unpublish", "archive"])
async def test_a_page_stored_after_a_close_read_its_boards_is_found_by_the_closes_ask(
    client, session, users, monkeypatch, action
) -> None:
    """A build can commit a benchmark's new page, keyed public, after the close read
    its boards; the close asks for the benchmark, so the pass finds that page too."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    await _keyed_boards(session)
    late = AnalyzeGroupStats(
        benchmark_id=benchmark.benchmark_id,
        group_id=uuid4(),
        partition_id="",
        trial_ids=[],
        run_group_ids=[],
    )
    read = benchmark_routes.owned_detail

    async def landing(db, principal, benchmark_id):
        """Store the page and its stale key after the close's drop, then read back."""
        db.add(late)
        await db.flush()
        stale = AnalyzePageKey(
            board_id=late.board_id, page_id=uuid4(), key=OPEN_BENCHMARK_KEY
        )
        db.add(stale)
        await db.flush()
        return await read(db, principal, benchmark_id)

    monkeypatch.setattr(benchmark_routes, "owned_detail", landing)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/{action}"
    closed = await client.post(path, headers=as_user(ADMIN))

    assert closed.status_code == 200, closed.text
    assert _held(await _written(session, [late.board_id])) == {OPEN_BENCHMARK_KEY}
    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)
    assert await _written(session, [late.board_id]) == set()


async def test_a_page_stored_after_a_deletions_start_is_found_by_its_ask(
    session, users
) -> None:
    """A build can commit a page of a benchmark whose deletion has started, after the
    start read its boards; the start asks for the benchmark, so the pass finds it."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _keyed_boards(session)
    await board_keys.drop_benchmark_board_keys(session, benchmark.benchmark_id)
    late = AnalyzeGroupStats(
        benchmark_id=benchmark.benchmark_id,
        group_id=uuid4(),
        partition_id="",
        trial_ids=[],
        run_group_ids=[],
    )
    session.add(late)
    await session.flush()
    stale = AnalyzePageKey(board_id=late.board_id, page_id=uuid4(), key=f"user:{OWNER}")
    session.add(stale)
    await session.flush()

    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)

    assert await _written(session, [late.board_id]) == set()


async def test_a_key_landed_after_a_definition_mark_is_taken_by_the_ask_it_stored(
    session, users
) -> None:
    """A key write that read a board unmarked can land its page keys after the mark's
    drop; the mark's commit stored an ask, whose pass leaves the marked page no key."""
    await _scored(session)
    boards = await _keyed_boards(session)
    landed = [
        {"board_id": board, "page_id": page, "key": key}
        for board, page, key in await _written(session, boards)
    ]
    await mark_boards(session, boards, DEFINITION)
    await session.execute(insert(AnalyzePageKey).on_conflict_do_nothing(), landed)
    assert await _written(session, boards)

    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)

    assert await _written(session, boards) == set()


async def test_the_asks_pass_waits_for_a_key_write_in_flight_and_takes_its_key(
    isolated_engine,
) -> None:
    """A locked write that read the rule before an unlocked drop commits its key after
    it; the pass the drop's ask starts waits for that write, then takes the key."""
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    board, page = uuid4(), uuid4()
    pending = None
    try:
        async with plain() as writer, writer.begin():
            await lock_board_keys(writer)
            writer.add(AnalyzePageKey(board_id=board, page_id=page, key="user:late"))
            await writer.flush()
            async with plain() as dropper, dropper.begin():
                await keys.drop_page_keys(dropper, [board])
            pending = asyncio.create_task(drain_page_key_asks(plain))
            async with plain() as observer:
                await _waits_on_a_lock(observer, pending)
        assert await asyncio.wait_for(pending, 30) == (True, False)
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async with plain() as check:
        assert await _written(check, [board]) == set()
        asks = sa.select(sa.func.count(AnalyzePageKeyAsk.ask_id))
        assert not await check.scalar(asks)


async def test_a_committed_ask_wakes_the_running_consumer_which_serves_it(
    isolated_engine, monkeypatch
) -> None:
    """The ask's insert trigger reaches the running consumer through a real listener,
    so a key a drop's commit leaves behind is taken with no worker start."""
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    wakes = WorkerWakes()
    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    wakes.resync()
    board, page = uuid4(), uuid4()
    stop, idle, served = asyncio.Event(), asyncio.Event(), asyncio.Event()
    drain = board_keys.drain_page_key_asks

    async def draining(factory) -> tuple[bool, bool]:
        """Report the empty start pass and the pass that served an ask."""
        result = await drain(factory)
        (served if result[0] else idle).set()
        return result

    monkeypatch.setattr(board_keys, "drain_page_key_asks", draining)
    running = asyncio.create_task(board_keys.page_key_asks(plain, stop))
    try:
        # Dropped after the start pass found nothing, so only the trigger can serve it.
        await asyncio.wait_for(idle.wait(), WAKE_DEADLINE_SECONDS)
        async with plain() as dropper, dropper.begin():
            await keys.drop_page_keys(dropper, [board])
            dropper.add(AnalyzePageKey(board_id=board, page_id=page, key="user:late"))
        await asyncio.wait_for(served.wait(), WAKE_DEADLINE_SECONDS)
        async with plain() as check:
            assert await _written(check, [board]) == set()
    finally:
        stop.set()
        await asyncio.wait_for(running, 3)
        await listener.close()


async def test_deleting_a_board_row_deletes_its_pages_keys(session, users) -> None:
    """A page key carries only its board's and page's ids, so the board row's delete
    trigger removes it and a later row of that page version starts with no key."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _keyed_boards(session)

    for table in (AnalyzeGroupStats, AnalyzeModelStats):
        await session.execute(
            sa.delete(table).where(table.benchmark_id == benchmark.benchmark_id)
        )

    assert await _written(session, boards) == set()


async def test_a_task_that_loses_a_key_takes_the_page_keys_it_held_up_in_its_commit(
    session, users
) -> None:
    """A member that stops being approved loses its benchmark's key, and its own write
    drops the page key that rested on it, before any pass; the owner's key stays."""
    benchmark, tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    boards = await _keyed_boards(session)
    shared = f"bench:{benchmark.benchmark_id}"
    assert shared in _held(await _written(session, boards))

    # A generated task is unapproved only while private, which its guard holds it to.
    tasks[0].visibility = TaskVisibility.PRIVATE
    tasks[0].generated_origin = GENERATED_ORIGIN_UNAPPROVED
    await session.flush()

    written = await _written(session, boards)
    assert shared not in _held(written)
    assert f"user:{OWNER}" in _held(written)
    assert written == await keys.page_keys(session, boards)


async def test_a_task_that_gains_the_signed_in_key_drops_no_page_key(
    session, users
) -> None:
    """Publishing swaps each member's own keys for the signed-in key in one write, and
    that key holds up every key the pages carried, so none is dropped."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    boards = await _keyed_boards(session)
    before = await _written(session, boards)
    assert f"bench:{benchmark.benchmark_id}" in _held(before)

    await _publish(session, benchmark)

    assert await _written(session, boards) == before


async def test_each_keys_holders_hold_it_and_the_signed_in_key(session, users) -> None:
    """The task drop keeps a page key while its task holds that key or the signed-in
    key, which is sound only while every candidate key's holders hold both."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    dataset, members, _families = await _dataset(session)
    await _group(session, dataset, members)
    await _group(session, dataset, members, kind="custom", creator=ADMIN)
    await _round(session, members)
    await _built(session)

    candidate = keys._candidates()
    rows = (await session.execute(sa.select(candidate.c.key, candidate.c.held))).all()

    assert {key for key, _holders in rows} == {
        f"user:{OWNER}",
        f"bench:{benchmark.benchmark_id}",
        OPEN_BENCHMARK_KEY,
        SIGNED_IN_KEY,
        EVIDENCE_KEY,
        f"user:{ADMIN}",
    }
    for key, holders in rows:
        assert {key, SIGNED_IN_KEY} <= set(holders)


async def test_the_database_holds_the_drop_this_module_states(session) -> None:
    """The migrated database's function body and trigger are this module's own and the
    migration's copy, so a change to one of them alone fails."""
    function, trigger = keys.page_key_sql()
    installed = await session.scalar(
        sa.text("SELECT prosrc FROM pg_proc WHERE proname = 'analyze_page_keys_narrow'")
    )
    fired = await session.execute(
        sa.text(
            "SELECT action_timing, event_manipulation, event_object_table"
            " FROM information_schema.triggers"
            " WHERE trigger_name = 'analyze_page_keys_narrow'"
        )
    )

    assert (function, trigger) == (MIGRATION.NARROW, MIGRATION.NARROW_TRIGGER)
    assert installed == function.split("$$")[1]
    assert fired.tuples().all() == [("AFTER", "DELETE", "task_keys")]


async def test_a_pass_whose_summary_fails_still_narrows_the_page(
    session, users, monkeypatch
) -> None:
    """The key write that stands in for a failed summary keys the benchmark's pages
    too: a run hidden from the owner takes the page back to the owner alone."""
    benchmark, tasks, _group_row = await _scored(session)
    await _share(session, benchmark, STRANGER)
    boards = await _keyed_boards(session)
    assert f"bench:{benchmark.benchmark_id}" in _held(await _written(session, boards))
    hidden = await _launch(session, benchmark, tasks, tasks)
    hidden.submitted_by, hidden.owner_only = STRANGER, True
    await session.flush()
    await store_group_keys(session, [hidden.group_id], created=True)
    session.add(RunGroupSummaryAsk(group_id=hidden.group_id))
    await session.flush()

    async def broken(_session, _group_id) -> bool:
        """A summary recalculation that fails."""
        raise RuntimeError("summary unavailable")

    monkeypatch.setattr(summaries, "refresh_group", broken)

    assert await summaries.drain_asks(worker_sessions(session)) == (True, True)
    assert _held(await _written(session, boards)) == {f"user:{OWNER}"}


async def test_an_owners_deleted_identity_takes_its_pages_keys_in_that_commit(
    session, users
) -> None:
    """A deleted identity empties its account's stored list, and the same commit asks
    for that account's boards, so its published benchmark's pages open to no one."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    boards = await _keyed_boards(session)
    assert OPEN_BENCHMARK_KEY in _held(await _written(session, boards))
    session.add(Identity(provider=PROVIDER, subject="user_owner", user_id=OWNER))
    await session.flush()

    lifecycle = IdentityLifecycle(worker_sessions(session), PROVIDER)
    assert await lifecycle.reconcile(AsyncMock(return_value=[_DELETED])) == 1

    assert await _written(session, boards) == set()


async def test_an_owner_mapped_as_its_deletion_page_is_read_has_its_pages_asked(
    session, users, monkeypatch
) -> None:
    """A sign-in can map the deleted subject to an account after the page read its
    accounts and before it locks the subject; that account's pages are asked too."""
    benchmark, _tasks, _group_row = await _scored(session)
    await _publish(session, benchmark)
    boards = await _keyed_boards(session)
    lock = lifecycles.identity_lock

    async def mapping(db, key, **options) -> None:
        """Map the subject to the owner just before the page takes its subject lock."""
        if key == f"{PROVIDER}\nuser_owner":
            db.add(Identity(provider=PROVIDER, subject="user_owner", user_id=OWNER))
            await db.flush()
        await lock(db, key, **options)

    monkeypatch.setattr(lifecycles, "identity_lock", mapping)
    lifecycle = IdentityLifecycle(worker_sessions(session), PROVIDER)
    assert await lifecycle.reconcile(AsyncMock(return_value=[_DELETED])) == 1

    assert await _written(session, boards) == set()


async def test_a_revoked_share_takes_the_creators_key_from_their_own_page(
    session, users
) -> None:
    """A personal group's page holds its creator's key while a benchmark share lets
    them read a private member; the revoke moves no task key, and its ask takes it."""
    benchmark, _tasks, _group_row = await _scored(session)
    dataset, members, _families = await _dataset(session)
    custom = await _group(session, dataset, members, kind="custom", creator=STRANGER)
    await _round(session, members)
    # One member turns private and stays readable to the sharee through the benchmark.
    members[0].visibility = TaskVisibility.PRIVATE
    member = CustomBenchmarkTask(
        benchmark_id=benchmark.benchmark_id,
        ordinal=99,
        task_id=members[0].task_id,
        task_digest=members[0].digest,
    )
    session.add(member)
    await _share(session, benchmark, STRANGER)
    await _keyed_boards(session)
    await drain_page_key_asks(worker_sessions(session))
    own = sa.select(AnalyzeDatasetStats.board_id).where(
        AnalyzeDatasetStats.group_id == custom
    )
    board = [await session.scalar(own)]
    assert _held(await _written(session, board)) == {f"user:{STRANGER}"}

    shared = sa.delete(CustomBenchmarkShare).where(
        CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
        CustomBenchmarkShare.user_id == STRANGER,
    )
    await session.execute(shared)

    assert await keys.page_keys(session, board) == set()
    assert await _written(session, board) == set()
    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)
    assert await _written(session, board) == set()


async def test_a_narrowed_list_drops_a_key_that_still_holds_and_its_pass_restores_it(
    session, users
) -> None:
    """The drop cannot ask a rule, so it takes the account's key from every page and
    board of theirs; the ask's pass writes back each one the lost share never fed."""
    await _scored(session)
    other, _other_tasks = await _benchmark(session, 1)
    other.owner_id = STRANGER
    await session.flush()
    await _share(session, other, OWNER)
    boards = await _keyed_boards(session)
    await drain_page_key_asks(worker_sessions(session))
    own = f"user:{OWNER}"
    on_boards = sa.select(sa.func.count()).where(
        AnalyzeBoardKey.board_id.in_(boards), AnalyzeBoardKey.key == own
    )
    assert own in _held(await _written(session, boards))
    assert (kept := await session.scalar(on_boards))

    shared = sa.delete(CustomBenchmarkShare).where(
        CustomBenchmarkShare.benchmark_id == other.benchmark_id,
        CustomBenchmarkShare.user_id == OWNER,
    )
    await session.execute(shared)

    assert own not in _held(await _written(session, boards))
    assert await session.scalar(on_boards) == 0
    assert await drain_page_key_asks(worker_sessions(session)) == (True, False)
    assert own in _held(await _written(session, boards))
    assert await session.scalar(on_boards) == kept


async def test_a_list_that_only_gains_a_key_keeps_the_accounts_own_keys(
    session, users
) -> None:
    """A share granted to an account widens its list, so the statement drops none of
    the account's own page or board keys."""
    await _scored(session)
    other, _other_tasks = await _benchmark(session, 1)
    other.owner_id = STRANGER
    await session.flush()
    boards = await _keyed_boards(session)
    own = f"user:{OWNER}"
    on_boards = sa.select(sa.func.count()).where(
        AnalyzeBoardKey.board_id.in_(boards), AnalyzeBoardKey.key == own
    )
    pages = await _written(session, boards)
    assert own in _held(pages)
    assert (kept := await session.scalar(on_boards))

    await _share(session, other, OWNER)

    assert await _written(session, boards) == pages
    assert await session.scalar(on_boards) == kept
