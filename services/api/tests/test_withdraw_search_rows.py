"""Contracts for removing packed search rows when a pinned task loses its readers."""

import re
from io import StringIO

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file

from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.services.zero_search_build import LOCK_PREFIX
from ge_api.testing import API_ROOT

_PACKED = (
    "benchmark_search_words",
    "benchmark_search_facets",
    "benchmark_search_digests",
)


def _statements(direction: str) -> list[str]:
    """Render the migration and split it outside its function body."""
    migration = load_python_file(
        str(API_ROOT / "migrations/versions"), "20261231_withdraw_search_rows.py"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        getattr(migration, direction)()
    parts = re.findall(r"(?:[^;$]|\$\$.*?\$\$)+", output.getvalue(), re.DOTALL)
    return [" ".join(part.split()) for part in parts if part.strip()]


def test_only_a_lost_signed_in_key_reaches_the_packed_rows() -> None:
    """A share or benchmark revoke deletes keys too, and must leave search alone."""
    function, trigger = _statements("upgrade")
    assert trigger == (
        "CREATE TRIGGER benchmark_search_withdraw_narrow AFTER DELETE ON task_keys "
        "REFERENCING OLD TABLE AS withdrawn "
        "FOR EACH STATEMENT EXECUTE FUNCTION benchmark_search_withdraw_narrow()"
    )
    signed_in = f"key = '{SIGNED_IN_KEY}'"
    guard, rest = function.split("RETURN NULL; END IF;", 1)
    assert f"IF NOT EXISTS (SELECT 1 FROM withdrawn WHERE {signed_in}) THEN" in guard
    named = rest.split(";")[0]
    assert "canonical_dataset_tasks" in named and f"w.{signed_in}" in named
    assert named.endswith("ORDER BY c.dataset_id)"), "two withdrawals could deadlock"


def test_a_withdrawal_locks_each_benchmark_before_it_deletes() -> None:
    """A delete that shares the lock's statement would miss rows a build just wrote."""
    function, _ = _statements("upgrade")
    lock = f"pg_advisory_xact_lock(hashtextextended('{LOCK_PREFIX}' || id, 0))"
    assert lock in function, "a build and a withdrawal would not take turns"
    before, after = function.split(lock)
    assert "DELETE FROM" not in before
    unlocked = after.split(";", 1)
    assert unlocked[0] == " FROM unnest(dataset_ids) AS id"
    deletes = re.findall(r"DELETE FROM (\w+) WHERE dataset_id = ANY", unlocked[1])
    assert tuple(deletes) == _PACKED
    assert "PERFORM mark_benchmark_search_stale(dataset_ids);" in unlocked[1]


def test_the_downgrade_drops_only_the_withdrawal() -> None:
    """The trigger goes before the function it calls."""
    assert _statements("downgrade") == [
        "DROP TRIGGER benchmark_search_withdraw_narrow ON task_keys",
        "DROP FUNCTION benchmark_search_withdraw_narrow()",
    ]
