"""The least-privilege view that answers whether a trial's agent worked."""

import alembic.op
import pytest
from alembic.util import load_python_file
from sqlalchemy.dialects import postgresql

from ge_api.services.trial_policy import agent_worked_sql
from ge_api.testing import API_ROOT


def _executed(monkeypatch: pytest.MonkeyPatch, direction: str) -> list[str]:
    """Run one direction of the migration and return its statements on one line each."""
    migration = load_python_file(
        str(API_ROOT / "migrations/versions"), "20261231_trial_agent_worked.py"
    )
    statements: list[str] = []
    monkeypatch.setattr(alembic.op, "execute", statements.append)
    getattr(migration, direction)()
    return [" ".join(statement.split()) for statement in statements]


def test_the_view_answers_the_shared_worked_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The view holds `agent_worked_sql` as it reads today and keeps its owner's rights:
    changing the rule takes a migration that replaces the view."""
    rule = agent_worked_sql().compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    assert _executed(monkeypatch, "upgrade") == [
        "CREATE VIEW public.trial_agent_worked AS "
        f"SELECT trials.trial_id, ({rule}) AS agent_worked FROM public.trials"
    ]


def test_downgrade_drops_only_the_view(monkeypatch: pytest.MonkeyPatch) -> None:
    """Going back a revision removes the view and touches no table."""
    assert _executed(monkeypatch, "downgrade") == [
        "DROP VIEW public.trial_agent_worked"
    ]
