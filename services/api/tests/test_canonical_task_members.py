"""The canonical member projection: one migration shape and one batched count
read."""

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


def _migration():
    """Load the projection migration outside Alembic's runner."""
    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261203_canonical_task_members.py"
    )
    spec = spec_from_file_location("canonical_task_members_migration", path)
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
