"""Each stored page's keys open it to the accounts its rule names and to no other."""

import re
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
)
from run_group_summary_support import _migration
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    AnalyzePageKey,
    AnalyzePageKeyAsk,
    User,
)
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmarkShare,
)
from ge_api.services import page_keys as keys
from ge_api.services.run_visibility import EVIDENCE_KEY, OPEN_BENCHMARK_KEY

#: The revision that creates `analyze_page_keys`, for its copy of the task drop.
MIGRATION = _migration(
    Path(__file__).parents[1] / "migrations/versions/20261130_analyze_page_keys.py"
)
#: The identity provider the deletion feed below reports for.
PROVIDER = "oidc:https://api.workos.com/:client_test"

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


def test_whole_pages_of_live_shared_organizations_offer_a_member_key() -> None:
    """Members include operators who do not hold bench:open."""
    member = "'org_member:' || CAST(custom_benchmarks.organization_id AS TEXT)"
    common = "ARRAY['audience:public', 'audience:signed_in']"
    for table in (AnalyzeGroupStats, AnalyzeModelStats):
        candidates = []
        for arm in keys._benchmark_keys(table):
            compiled = arm.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
            sql = " ".join(str(compiled).split())
            if f"{member} AS key" in sql:
                candidates.append(sql)
        assert len(candidates) == 1
        sql = candidates[0]
        assert f"array_append({common}, {member}) AS held" in sql
        assert (
            "organizations.organization_id = custom_benchmarks.organization_id" in sql
        )
        assert "organizations.kind = 'shared'" in sql
        assert "cardinality(users.permissions) > 0" in sql
        assert "run_group_keys.key = ANY (users.permissions)" in sql
        # The live-public exception inside the whole-page check also tests both dates.
        assert sql.count("custom_benchmarks.archived_at IS NULL") == 2
        assert sql.count("custom_benchmarks.deletion_started_at IS NULL") == 2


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


def test_an_open_page_may_list_its_own_benchmarks_history() -> None:
    """Only `bench:open` passes a task on `public_history`, asked of the page's own
    benchmark; read from the compiled statement, since only a database runs it."""
    compiled = keys._granted([uuid4()]).compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).split())
    clause = sql.split("tasks.task_id = ANY (candidate.tasks)", 1)[1]
    clause = clause.split("analyze_board_parts", 1)[0]
    opened = re.search(
        r"AND NOT \(candidate\.key = %\((\w+)\)s AND tasks\.case_key IS NULL AND NOT "
        r"\(EXISTS \(SELECT 1 FROM tasks AS (\w+) WHERE \2\.task_id = tasks\.task_id "
        r"AND \2\.generated_origin = ",
        clause,
    )
    assert opened is not None
    assert compiled.params[opened.group(1)] == OPEN_BENCHMARK_KEY
    held = re.search(
        r"EXISTS \(SELECT \* FROM ([\w, ]+) WHERE (custom_benchmark_tasks\..*)", clause
    )
    assert held is not None
    # `candidate` here would let any benchmark's history open every benchmark's page.
    assert set(held.group(1).split(", ")) == {
        "custom_benchmark_tasks",
        "custom_benchmarks",
        "tasks AS held_version",
    }
    for condition in (
        "custom_benchmark_tasks.benchmark_id = candidate.benchmark_id",
        "held_version.digest = custom_benchmark_tasks.task_digest",
        "held_version.org = tasks.org AND held_version.name = tasks.name",
        "held_version.version > tasks.version",
        "custom_benchmarks.visibility = ",
        "custom_benchmarks.archived_at IS NULL",
        "custom_benchmarks.deletion_started_at IS NULL",
        "task_id = held_version.task_id AND tasks_",
    ):
        assert condition in held.group(2)


async def test_closing_a_tasks_pages_drops_only_the_open_key_and_asks_by_task() -> None:
    """The drop finds the pages by the task and keeps every other key; the ask names
    the task, so the worker also reaches a page stored after the drop read them."""
    board, tasks = uuid4(), [uuid4(), uuid4()]
    session = AsyncMock()
    session.scalars.return_value = [board]
    await keys.close_task_pages(session, tasks)
    listed = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    assert str(listed).count("task_ids &&") == len(_PAGE_TABLES)
    assert tasks in listed.params.values()
    ran = [call.args for call in session.execute.await_args_list]
    (deleted,) = [args[0] for args in ran if isinstance(args[0], sa.Delete)]
    dropped = deleted.compile(dialect=postgresql.dialect())
    assert "analyze_page_keys.key = " in str(dropped)
    assert OPEN_BENCHMARK_KEY in dropped.params.values()
    asked = [
        args[1]
        for args in ran
        if isinstance(args[0], sa.Insert)
        and args[0].table.name == AnalyzePageKeyAsk.__tablename__
        and len(args) > 1
    ]
    assert asked == [[{"task_id": task} for task in tasks]]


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


def _held(written: set[tuple[UUID, UUID, str]]) -> set[str]:
    """The keys among stored page key rows."""
    return {key for _board, _page, key in written}
