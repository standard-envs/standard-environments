"""Exercise the reader grant writer's decisions without a test database."""

from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
import sqlglot
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp
from test_authorized_analyze_grants import _eval_pg_expr

from ge_api.services import reader_page_grants as grants

BENCHMARK, BOARD, PAGE, GROUP = (uuid4() for _ in range(4))
VERSION = grants.Page(
    BOARD,
    PAGE,
    BENCHMARK,
    None,
    GROUP,
    "",
    True,
    0,
    datetime(2026, 12, 30, tzinfo=UTC),
    [],
    [],
    [],
)


def _params(statement: Any) -> dict[str, Any]:
    """Return the values PostgreSQL receives for the mutation."""
    return statement.compile(dialect=postgresql.dialect()).params


def _target(statement: Any) -> str:
    """Return the table named by the mutation."""
    table = statement.table
    assert isinstance(table, sa.Table)
    return table.name


@pytest.mark.parametrize(("kind", "blocked"), [("personal", False), ("shared", True)])
def test_only_shared_organization_blocks_owner_hidden_version(
    kind: str, blocked: bool
) -> None:
    """A personal organization grants no additional reader access to the version."""
    sql = str(
        grants._admission(VERSION).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    statement = sqlglot.parse_one(sql, read="postgres")
    organizations = [
        candidate.this
        for candidate in statement.find_all(exp.Exists)
        if candidate.this.args.get("from_")
        and candidate.this.args["from_"].this.name == "organizations"
        and any(
            column.table == "tasks" and column.name == "organization_id"
            for column in candidate.this.find_all(exp.Column)
        )
    ]
    assert len(organizations) == 1
    scope = organizations[0].args["where"].this
    assert (
        _eval_pg_expr(
            scope,
            {
                "organizations.kind": kind,
                "organizations.organization_id": "held-org",
                "tasks.organization_id": "held-org",
            },
        )
        is blocked
    )


def _writer(generation: int) -> tuple[AsyncSession, Mock, AsyncMock, AsyncMock]:
    """Return a publisher session that sees the requested generation under its lock."""
    transaction = Mock(rollback=AsyncMock())
    execute = AsyncMock()
    scalar = AsyncMock(side_effect=[generation, True])
    writer: AsyncSession = Mock(
        execute=execute,
        scalar=scalar,
        begin_nested=Mock(return_value=nullcontext(transaction)),
    )
    return writer, transaction, execute, scalar


@pytest.mark.parametrize("observed", [9, 10])
async def test_generation_fences_the_grant_and_its_ack(
    monkeypatch: pytest.MonkeyPatch, observed: int
) -> None:
    """A newer withdrawal can neither gain an old grant nor lose its pending ask."""
    writer, transaction, execute, _ = _writer(observed)
    monkeypatch.setattr(grants, "_mirror", AsyncMock())
    monkeypatch.setattr(grants, "lock_owners", AsyncMock())
    await grants._publish(writer, BOARD, grants.Answer(9, VERSION, set(), set(), True))
    writes = [
        call.args[0]
        for call in execute.await_args_list
        if isinstance(call.args[0], sa.Insert | sa.Update | sa.Delete)
    ]
    if observed == 10:
        assert writes == []
        transaction.rollback.assert_awaited_once()
    else:
        put, ack = writes
        assert _target(put) == "analyze_reader_page_grants"
        assert _params(put)["page_id"] == PAGE
        assert _params(put)["key"] == f"bench:{BENCHMARK}"
        assert _params(put)["updating"] is False
        assert _target(ack) == "analyze_reader_page_asks"
        assert set(_params(ack).values()) == {BOARD, 9}


async def test_new_dependencies_rearm_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unseen dependency becomes a watch before its next admission snapshot."""
    writer, _, execute, scalar = _writer(9)
    monkeypatch.setattr(grants, "lock_owners", AsyncMock())
    dependency = uuid4()
    await grants._publish(
        writer, BOARD, grants.Answer(9, VERSION, set(), {dependency}, None)
    )
    put, rearm = [
        call.args[0]
        for call in execute.await_args_list
        if isinstance(call.args[0], sa.Insert | sa.Update | sa.Delete)
    ]
    assert _target(put) == "analyze_reader_page_inputs"
    assert _target(rearm) == "analyze_reader_page_asks"
    assert set(_params(rearm).values()) == {BOARD, 9}
    assert scalar.await_count == 1
    checked = scalar.await_args
    assert checked is not None
    assert set(_params(checked.args[0]).values()) == {BOARD}


@pytest.mark.parametrize("fresh", [None, False, True])
async def test_only_a_fresh_version_receives_a_grant(fresh: bool | None) -> None:
    """Score debt keeps the existing version updating; denial removes it."""
    writer, _, execute, _ = _writer(9)
    await grants._settle(writer, BOARD, VERSION, set(), set(), None, fresh)
    statements = [call.args[0] for call in execute.await_args_list]
    assert all(_target(stmt) == "analyze_reader_page_grants" for stmt in statements)
    if fresh:
        [put] = statements
        assert isinstance(put, sa.Insert)
        assert _params(put)["page_id"] == PAGE
        assert _params(put)["updating"] is False
    elif fresh is False:
        drop, mark = statements
        assert isinstance(drop, sa.Delete) and isinstance(mark, sa.Update)
        assert set(_params(drop).values()) == {BOARD, PAGE}
        assert set(_params(mark).values()) == {BOARD, PAGE, True}
    else:
        [drop] = statements
        assert isinstance(drop, sa.Delete)
        assert set(_params(drop).values()) == {BOARD}


@pytest.mark.parametrize(
    "blocked_table", [None, "run_groups", "trials", "job_submissions", "tasks"]
)
def test_any_non_owner_extra_evidence_refuses_the_page(
    blocked_table: str | None,
) -> None:
    """A single private group, rooted trial/job or hidden task version is enough."""
    sql = str(
        grants._admission(VERSION).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    statement = sqlglot.parse_one(sql, read="postgres")
    blockers = {"run_groups", "trials", "job_submissions", "tasks"}

    def exists_table(node: Any) -> str | None:
        """Read the primary evidence table from one existence clause."""
        if isinstance(node, exp.Exists) and node.this.args.get("from_"):
            return node.this.args["from_"].this.name
        return None

    def fixture_answer(node: Any) -> Any:
        """Answer one evidence query with its controlled fixture value."""
        table = exists_table(node)
        return exp.Boolean(this=table == blocked_table) if table in blockers else node

    for excluded in statement.find_all(exp.Not):
        # Replace the evidence queries at their top level with fixture answers.
        branch = excluded.this.unnest()
        children = list(branch.flatten())
        if {exists_table(child) for child in children} == blockers:
            result = excluded.copy().transform(fixture_answer)
            assert _eval_pg_expr(result, {}) is (blocked_table is None)
            return
    pytest.fail("admission does not check all extra-evidence paths together")


async def test_startup_seeds_missing_pages_without_replacing_pending() -> None:
    """Recover both stored page kinds without advancing a previously queued ask."""
    session = Mock(execute=AsyncMock())
    factory = Mock(begin=Mock(return_value=nullcontext(session)))

    await grants.seed_reader_page_asks(factory)

    insert = session.execute.await_args_list[-1].args[0]
    sql = str(
        insert.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    statement = sqlglot.parse_one(sql, read="postgres")
    assert statement.this.this.name == "analyze_reader_page_asks"
    assert statement.args["conflict"].args["action"].name == "DO NOTHING"
    selection = statement.expression
    assert {table.name for table in selection.find_all(exp.Table)} == {
        "analyze_reader_group_stats",
        "analyze_reader_model_stats",
        "custom_benchmarks",
        "analyze_reader_page_grants",
    }
    for arm in selection.find(exp.Union).flatten():
        predicates = arm.args["where"].this
        eligible = next(
            test for test in predicates.flatten() if "deletion_started_at" in test.sql()
        )
        assert isinstance(eligible, exp.Is) and isinstance(
            eligible.expression, exp.Null
        )


async def test_drain_keeps_working_when_a_sibling_ask_was_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Model writer's acknowledgment leaves a Standard request actionable."""
    model_board = uuid4()
    model = VERSION._replace(board_id=model_board, group_id=None, settings_id=uuid4())
    snapshot = {
        model_board: grants.Answer(8, model, set(), set(), True),
        BOARD: grants.Answer(9, VERSION, set(), set(), True),
    }
    pending = {BOARD: 9}

    async def execute(statement: Any) -> Mock:
        """Consume a matching request; the Model request is already gone."""
        if (
            isinstance(statement, sa.Delete)
            and _target(statement) == "analyze_reader_page_asks"
        ):
            board, generation = _params(statement).values()
            if pending.get(board) == generation:
                del pending[board]
        return Mock(
            tuples=Mock(return_value=Mock(all=Mock(return_value=list(pending.items()))))
        )

    async def scalar(statement: Any) -> int | bool | None:
        """Return a current generation or the fixture's positive admission."""
        if "analyze_reader_page_asks" in str(statement):
            return pending.get(next(iter(_params(statement).values())))
        return True

    transaction = Mock(rollback=AsyncMock())
    session = Mock(
        execute=AsyncMock(side_effect=execute),
        scalar=AsyncMock(side_effect=scalar),
        begin_nested=Mock(return_value=nullcontext(transaction)),
    )
    factory = Mock(begin=Mock(return_value=nullcontext(session)))
    monkeypatch.setattr(grants, "_answers", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(grants, "_mirror", AsyncMock())
    monkeypatch.setattr(grants, "lock_owners", AsyncMock())
    monkeypatch.setattr(grants, "lock_analyze_grants", AsyncMock())

    assert await grants.drain_reader_page_asks(factory) == (True, False)
    assert pending == {}
