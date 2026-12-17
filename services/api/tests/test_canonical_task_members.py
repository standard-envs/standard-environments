"""The canonical member projection: one migration shape and one batched count
read."""

import re
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.services import dataset_reads
from ge_core.ports.identity import Principal, Role

DATASET = UUID("11111111-1111-4111-8111-111111111111")
TASK = UUID("22222222-2222-4222-8222-222222222222")


def _migration(name: str = "20261203_canonical_task_members.py"):
    """Load the projection migration, or the one named, outside Alembic's runner."""
    path = Path(__file__).parents[1] / "migrations/versions" / name
    spec = spec_from_file_location(f"migration_{path.stem}", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_member_projection_pins_the_task_fields_and_maintains_them() -> None:
    """One projection table, seeded and kept current by the three source triggers."""
    module = _migration()
    op = MagicMock()
    with patch.object(module, "op", op):
        module.upgrade()

    executed = "\n".join(call.args[0] for call in op.execute.call_args_list)
    assert "INSERT INTO canonical_dataset_task_members" in executed
    assert "task_taxonomy_assignments" in executed
    assert "search_text" in executed and "concat_ws(' ', t.name, t.title)" in executed
    assert "CREATE TRIGGER canonical_member_after_task" in executed
    assert "CREATE TRIGGER canonical_member_after_taxonomy" in executed
    assert "CREATE TRIGGER canonical_member_after_membership" in executed
    assert "ON CONFLICT (dataset_id, ordinal) DO UPDATE" in executed
    assert "ON CONFLICT (dataset_id, ordinal) DO NOTHING" in executed
    assert "ix_canonical_task_members_ordinal" not in executed
    assert any(
        call.args[0] == "canonical_dataset_task_members"
        for call in op.create_table.call_args_list
    )


def test_a_rerun_after_a_failed_search_backfill_replaces_what_it_committed() -> None:
    """Opening the backfill's autocommit block commits the search trigger's DDL, so a
    rerun after a failed backfill finds both objects and replaces them."""
    module = _migration("20261216_member_search_text.py")
    op = MagicMock()
    with patch.object(module, "op", op):
        module.upgrade()

    names = [name for name, _, _ in op.mock_calls]
    block = names.index("get_context().autocommit_block().__enter__")
    committed = "\n".join(
        args[0] for name, args, _ in op.mock_calls[:block] if name == "execute"
    )
    assert "CREATE OR REPLACE FUNCTION canonical_member_search_text()" in committed
    assert "CREATE OR REPLACE TRIGGER canonical_member_search_text" in committed
    assert not re.search(r"\bCREATE\s+(FUNCTION|TRIGGER)\b", committed)


@pytest.mark.anyio
async def test_membership_counts_are_one_batched_read(monkeypatch) -> None:
    """The count read selects the page's members once, then calls the shared count
    helper."""
    rows = MagicMock()
    rows.all.return_value = [(TASK, SimpleNamespace(org="org", name="task"))]
    session = AsyncMock()
    session.execute.return_value = rows
    graded = AsyncMock(return_value={("org", "task"): (4, 2)})
    monkeypatch.setattr(dataset_reads, "graded_counts", graded)

    counts = await dataset_reads.membership_counts(session, None, DATASET, [TASK])

    assert counts[TASK][:2] == (4, 2)
    statement = session.execute.await_args.args[0]
    compiled = statement.compile()
    assert compiled.params["dataset_id_1"] == DATASET
    assert "canonical_dataset_tasks.task_id IN" in str(statement)
    graded.assert_awaited_once()


@pytest.mark.anyio
async def test_membership_counts_applies_the_viewer_rule(monkeypatch) -> None:
    """A signed-in count read evaluates `visible_to` with that principal."""
    rows = MagicMock()
    rows.all.return_value = [(TASK, SimpleNamespace(org="org", name="task"))]
    session = AsyncMock()
    session.execute.return_value = rows
    counts = {("org", "task"): (1, 1)}
    monkeypatch.setattr(dataset_reads, "graded_counts", AsyncMock(return_value=counts))
    viewer = Principal(user_id="alice", role=Role.CONTRIBUTOR)
    visible = MagicMock(return_value=sa.true())
    monkeypatch.setattr(dataset_reads, "visible_to", visible)

    await dataset_reads.membership_counts(session, viewer, DATASET, [TASK])

    visible.assert_called_once_with(viewer)


def test_the_statement_refresh_is_set_based() -> None:
    """Every set-based source statement is one trigger; membership INSERTs keep the
    row upsert."""
    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261204_canonical_member_statement_triggers.py"
    )
    spec = spec_from_file_location("canonical_task_statement_migration", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    op = MagicMock()
    with patch.object(module, "op", op):
        module.upgrade()

    executed = "\n".join(call.args[0] for call in op.execute.call_args_list)
    assert executed.count("FOR EACH STATEMENT") == 6
    assert executed.count("REFERENCING") == 6
    assert "pg_advisory_xact_lock" not in executed
    assert "CREATE TRIGGER canonical_member_membership_insert AFTER INSERT" in executed
    assert "DELETE FROM canonical_dataset_task_members" in executed
    assert "ON CONFLICT (dataset_id, ordinal) DO UPDATE" in executed
    assert "ORDER BY m.dataset_id, m.ordinal" in executed
    assert "CREATE TRIGGER canonical_member_statement_task" in executed
    assert "CREATE TRIGGER canonical_member_statement_taxonomy_insert" in executed
    assert "CREATE TRIGGER canonical_member_statement_membership_delete" in executed
    assert "IS DISTINCT FROM" in executed
    assert "EXECUTE FUNCTION refresh_member_tasks_task_update()" in executed

    down = MagicMock()
    with patch.object(module, "op", down):
        module.downgrade()
    downgraded = "\n".join(call.args[0] for call in down.execute.call_args_list)
    assert "CREATE OR REPLACE FUNCTION upsert_canonical_task_members" in downgraded
    assert "CREATE OR REPLACE FUNCTION refresh_member_for_task" in downgraded
    assert "CREATE OR REPLACE FUNCTION refresh_member_from_membership" in downgraded
    assert "CREATE TRIGGER canonical_member_after_task" in downgraded
    assert "CREATE TRIGGER canonical_member_after_taxonomy" in downgraded
    assert "CREATE TRIGGER canonical_member_after_membership" in downgraded
    assert "DROP FUNCTION IF EXISTS refresh_member_tasks(uuid[], boolean)" in downgraded
    assert "DROP TRIGGER IF EXISTS canonical_member_statement_task" in downgraded
    assert "DROP TRIGGER IF EXISTS canonical_member_statement_taxonomy" in downgraded
