"""Each stored page's keys open it to the accounts its rule names and to no other."""

import asyncio
import re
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
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from analyze_board_public_support import _dataset, _group, _round
from leaderboard_model_lifetime_support import _setup
from test_run_group_summary_consumer import WAKE_DEADLINE_SECONDS
from transaction_lock_order_support import _waits_on_a_lock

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
from ge_api.services import ask_consumer, board_keys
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
#: Each table that stores a page.
_PAGE_TABLES = (
    AnalyzeGroupStats,
    AnalyzeDatasetStats,
    AnalyzeModelStats,
    AnalyzeDatasetModelStats,
)


async def _stored(session: AsyncSession) -> dict[UUID, tuple[UUID, UUID | None]]:
    """Every stored page by its id: its board, and its group where its table has one."""
    pages: dict[UUID, tuple[UUID, UUID | None]] = {}
    for table in _PAGE_TABLES:
        rows = await session.execute(
            sa.select(
                table.page_id, table.board_id, getattr(table, "group_id", sa.null())
            )
            .where(table.page_id.is_not(None))
            .execution_options(populate_existing=True)
        )
        for page_id, board_id, group_id in rows:
            pages[page_id] = (board_id, group_id)
    return pages


async def _key_runs(session: AsyncSession) -> None:
    """Store every run group's and trial's keys, as the passes do after a launch."""
    await store_group_keys(session)
    await store_trial_keys(session)


async def _built(session: AsyncSession) -> dict[UUID, tuple[UUID, UUID | None]]:
    """The stored pages once every queued score is built and every run is keyed."""
    await drain_score_queue(session)
    await _key_runs(session)
    pages = await _stored(session)
    assert pages
    return pages


async def _carried(session: AsyncSession) -> set[tuple[UUID, str]]:
    """Each calculated key of every stored page, as (page, key)."""
    boards = {board for board, _group in (await _stored(session)).values()}
    return {(page, key) for _board, page, key in await keys.page_keys(session, boards)}


async def _keyed(session: AsyncSession, user: str) -> set[UUID]:
    """The stored pages carrying a key of *user*'s stored list, Zero's match."""
    held = set(
        await session.scalar(sa.select(User.permissions).where(User.user_id == user))
    )
    return {page for page, key in await _carried(session) if key in held}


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












def test_a_purged_runs_trial_leaves_the_page_to_operators() -> None:
    """The rule opens a page covering a purged run's trial to the operators' key alone;
    read from the compiled statement, since only a database runs it."""
    # Review finding (a string match is tautological) shown invalid: it fails with the
    # clause cut or its key changed, the run-delete test holds the stored rows, and a
    # row test of the operators' branch builds a scored benchmark (8 s, Tests rule 9).
    compiled = keys._granted([uuid4()]).compile(dialect=postgresql.dialect())
    clause = re.search(
        r"%\((\w+)\)s = ANY \(candidate\.held\) OR NOT \(EXISTS \(SELECT \* FROM "
        r"unnest\(candidate\.trials\) AS trial\(id\), trials, job_submissions WHERE "
        r"trials\.trial_id = trial\.id AND job_submissions\.job_id = trials\.job_id "
        r"AND job_submissions\.purged_at IS NOT NULL\)\)",
        " ".join(str(compiled).split()),
    )
    assert clause is not None
    assert compiled.params[clause.group(1)] == EVIDENCE_KEY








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




async def _keyed_boards(session: AsyncSession) -> set[UUID]:
    """The boards of the stored pages, built, keyed and holding their stored keys."""
    boards = {board for board, _group in (await _built(session)).values()}
    await store_board_keys(session, boards)
    assert await _written(session, boards)
    return boards


def _held(written: set[tuple[UUID, UUID, str]]) -> set[str]:
    """The keys among stored page key rows."""
    return {key for _board, _page, key in written}




























































