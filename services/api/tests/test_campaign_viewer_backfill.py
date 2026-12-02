"""The campaign-viewer migration seeds rows with the rules REST reads."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import MagicMock, patch


def _migration():
    """Load the migration module outside Alembic's runner."""
    path = Path(__file__).parents[1] / "migrations/versions/20261202_campaign_viewers.py"
    spec = spec_from_file_location("campaign_viewers_migration", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_backfill_seeds_the_same_viewers_and_starter_rule_rest_uses() -> None:
    """The viewer set is the starter, group submitters and claimers; may-end is alone."""
    module = _migration()
    op = MagicMock()
    with patch.object(module, "op", op):
        module.upgrade()

    executed = "\n".join(call.args[0] for call in op.execute.call_args_list)
    assert "INSERT INTO campaign_viewers" in executed
    assert "run_groups" in executed
    assert "campaign_tasks" in executed
    assert "submitted_by" in executed and "contributor_user_id" in executed
    assert "started_by" in executed
    assert "sha256" in executed and "ON CONFLICT" in executed
    assert "jsonb_agg" in executed and "ORDER BY" in executed
    assert "claimed_at IS NULL" in executed
    assert "UPDATE campaigns" in executed
    assert "starter_may_end" in executed
    assert "status = 'filling'" in executed
    assert "status = 'open'" in executed
    # The table and column the writes use are created before the rows are seeded.
    assert any(call.args[0] == "campaign_viewers" for call in op.create_table.call_args_list)
    assert any(call.args[0] == "campaigns" for call in op.add_column.call_args_list)
