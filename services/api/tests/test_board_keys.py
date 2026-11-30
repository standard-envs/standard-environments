"""Each stored board's keys open it to the accounts `zero_readable_boards` serves."""

from collections.abc import Collection
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_analyze_board import _scored
from test_analyze_board_public import _board, _dataset, _group, _round
from test_custom_benchmark_delete_api import _confirm, _preview, _seeded
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER

from ge_api.db.tables import (
    AnalyzeBoardKey,
    AnalyzeDatasetJudgeStats,
    AnalyzeGroupStats,
    RunListAsk,
    User,
)
from ge_api.services import run_list_rows as stored
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.board_keys import (
    board_keys,
    store_board_keys,
)
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.score_projection import drain_queued
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.testing import as_user, drain_score_queue, worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal

#: A contributor, an operator and a second contributor, each with a stored list.
VIEWERS = (OWNER, ADMIN, STRANGER)


async def _written(
    session: AsyncSession, board_ids: Collection[UUID]
) -> set[tuple[UUID, str]]:
    """Every stored key of *board_ids*."""
    rows = await session.execute(
        sa.select(AnalyzeBoardKey.board_id, AnalyzeBoardKey.key).where(
            AnalyzeBoardKey.board_id.in_(board_ids)
        )
    )
    return set(rows.tuples())


async def _served(
    session: AsyncSession, user: str, board_ids: Collection[UUID]
) -> set[UUID]:
    """The boards of *board_ids* holding a key of *user*'s stored list, Zero's match."""
    held = set(
        await session.scalar(sa.select(User.permissions).where(User.user_id == user))
    )
    return {board for board, key in await _written(session, board_ids) if key in held}


async def _ruled(
    session: AsyncSession, user: str, board_ids: Collection[UUID]
) -> set[UUID]:
    """The boards of *board_ids* the per-viewer rule serves *user*."""
    role = await session.scalar(sa.select(User.role).where(User.user_id == user))
    principal = Principal(user_id=user, role=role)
    return await zero_readable_boards(session, principal, set(board_ids))


async def _benchmark_boards(session: AsyncSession, benchmark) -> set[UUID]:
    """The stored boards of *benchmark*'s groups, built."""
    await drain_score_queue(session)
    built = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
    )
    boards = set(await session.scalars(built))
    assert boards
    return boards


async def test_a_benchmark_board_is_built_holding_its_owners_key_alone(
    session, users
) -> None:
    """A custom board is calculated as its owner sees it, so its build stores the
    owner's key and no audience's: an operator and another account match nothing."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)

    assert await _written(session, boards) == {(b, f"user:{OWNER}") for b in boards}
    for user in VIEWERS:
        assert await _served(session, user, boards) == await _ruled(
            session, user, boards
        )
    assert await _served(session, OWNER, boards) == boards


async def test_a_dataset_board_is_built_holding_each_audience_the_rule_serves(
    session, users
) -> None:
    """A public group's board and the judge pairing hold the signed-in and operator
    keys; a custom group's holds its creator's key alone."""
    dataset, members, _families = await _dataset(session)
    public = await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator=ADMIN)
    await _round(session, members)
    await drain_score_queue(session)
    open_board = (await _board(session, dataset, public)).board_id
    own_board = (await _board(session, dataset, custom)).board_id
    ids = [open_board, own_board]
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset)
    if judge is not None:
        ids.append(judge.board_id)

    written = await _written(session, ids)
    assert {(open_board, SIGNED_IN_KEY), (open_board, EVIDENCE_KEY)} <= written
    assert {key for board, key in written if board == own_board} == {f"user:{ADMIN}"}
    for user in VIEWERS:
        assert await _served(session, user, ids) == await _ruled(session, user, ids)
    assert await _served(session, STRANGER, ids) == set(ids) - {own_board}


async def test_the_status_read_says_replicated_by_the_stored_keys(
    client, session, users
) -> None:
    """The page waits for the replica only when Zero will answer: the status's
    `replicated` is the stored keys' match, false once the board holds none."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status"

    async def replicated() -> bool:
        """What the owner's status read says."""
        response = await client.get(
            path, params={"group_id": str(LEGACY_GROUP_ID)}, headers=as_user(OWNER)
        )
        assert response.status_code == 200, response.text
        return response.json()["replicated"]

    assert await replicated() is True
    await session.execute(
        sa.delete(AnalyzeBoardKey).where(AnalyzeBoardKey.board_id.in_(boards))
    )
    # The rule still serves the owner: with no stored key the page is sent to REST.
    assert await _ruled(session, OWNER, boards) == boards
    assert await replicated() is False


async def test_a_trial_whose_keys_change_has_its_boards_asked_in_the_same_pass(
    session, users
) -> None:
    """A task another contributor turns private asks for its runs; the pass that
    changes their trials' keys asks the rule for the boards covering them, both ways."""
    benchmark, tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    assert await _served(session, OWNER, boards) == boards

    # The owner would now read this member aliased, so the rule serves it no board.
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    assert await _ruled(session, OWNER, boards) == set()
    assert await _served(session, OWNER, boards) == boards
    await stored.drain_run_asks(factory)
    assert await _written(session, boards) == set()

    # Listed, every account reads the member again, and the pass gives the key back.
    tasks[0].visibility, tasks[0].state = TaskVisibility.LISTED, ReviewState.ACCEPTED
    tasks[0].provenance = TaskProvenance.CONTRIBUTED
    await session.flush()
    await stored.drain_run_asks(factory)
    assert await _served(session, OWNER, boards) == boards


async def test_a_run_that_cannot_be_rewritten_takes_its_boards_keys_when_withheld(
    session, users, monkeypatch
) -> None:
    """A run whose rewrite fails is withheld with its trial keys, maybe for long: the
    withholding itself asks the rule for the boards covering it."""
    benchmark, tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    store = stored.store_trial_keys

    async def breaks(_db, _job_ids=None):
        """Fail every key write."""
        raise RuntimeError("the key write broke")

    monkeypatch.setattr(stored, "store_trial_keys", breaks)
    assert await stored.drain_run_asks(factory) == (True, True)
    assert await _written(session, boards) == set()

    monkeypatch.setattr(stored, "store_trial_keys", store)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await _written(session, boards) == set()


async def test_starting_a_benchmarks_deletion_drops_its_boards_keys(
    client, session, users
) -> None:
    """A delete that leaves the benchmark archived over another account's runs keeps
    its board rows; the rule serves none of them, so the delete drops their keys."""
    benchmark, _tasks, _group_row = await _seeded(session, submitted_by=STRANGER)
    boards = await _benchmark_boards(session, benchmark)
    await store_board_keys(session, boards)
    before = await _written(session, boards)
    assert before == await board_keys(session, boards) and before

    token = (await _preview(client, benchmark)).json()["preview_token"]
    confirmed = await _confirm(client, benchmark, token)

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["outcome"] == "archived"
    kept = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.board_id.in_(boards)
    )
    assert set(await session.scalars(kept)) == boards
    assert await _written(session, boards) == set()


async def test_worker_start_writes_every_boards_keys(session, users) -> None:
    """The table starts empty and no ask names a board, so worker start makes every
    stored board's keys the rule's and removes a key the rule does not give."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    calculated = await board_keys(session, boards)
    assert calculated == {(b, f"user:{OWNER}") for b in boards}
    # Worker start is its own transaction; here the fixture's asks share this one.
    await session.execute(sa.delete(RunListAsk))
    await session.execute(sa.delete(AnalyzeBoardKey))
    stray = next(iter(boards))
    session.add(AnalyzeBoardKey(board_id=stray, key=SIGNED_IN_KEY))
    await session.flush()

    await stored.ask_for_stale_rows(worker_sessions(session))

    assert await _written(session, boards) == calculated


async def test_worker_start_drops_more_keys_than_one_statement_binds(session) -> None:
    """asyncpg binds at most 32767 parameters: the start pass asks the rule for every
    board and drops every stray key in array binds, however many there are."""
    await session.execute(
        sa.text(
            "INSERT INTO analyze_board_keys (board_id, key) SELECT "
            "gen_random_uuid(), 'audience:signed_in' FROM generate_series(1, 40000)"
        )
    )

    await store_board_keys(session)

    assert await session.scalar(sa.select(sa.func.count(AnalyzeBoardKey.key))) == 0


async def test_keys_that_stay_are_not_written_again(session, users) -> None:
    """Zero is told of every row write, so a pass that changes nothing writes none:
    each key row keeps its row version."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    version = sa.text(
        "SELECT board_id, key, xmin::text, ctid::text FROM analyze_board_keys"
    )
    before = (await session.execute(version)).all()
    assert before

    await store_board_keys(session, boards)
    await store_board_keys(session)

    assert (await session.execute(version)).all() == before


async def test_deleting_a_board_row_deletes_its_keys(session, users) -> None:
    """A key row carries only its board's id, so the board row's delete trigger
    removes it with the parts."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    assert await _written(session, boards)

    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )

    assert await _written(session, boards) == set()


@pytest.mark.parametrize("user", VIEWERS)
async def test_an_account_the_rule_serves_no_board_matches_no_stored_key(
    session, users, user
) -> None:
    """A deactivated account's stored list is empty, so no stored key opens a board
    to it, whatever the board holds."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    await session.execute(
        sa.update(User).where(User.user_id == user).values(is_active=False)
    )

    assert await _served(session, user, boards) == set()
