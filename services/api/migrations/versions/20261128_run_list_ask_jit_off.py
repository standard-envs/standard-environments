"""Disable JIT on the run_list_ask_* trigger functions.

The 30 `run_list_ask_*` functions are AFTER INSERT/UPDATE/DELETE ... FOR EACH
STATEMENT triggers. The read-only production EXPLAIN of the largest one
(`run_list_ask_tasks`) measured a 125-250 ms JIT cost per statement (planning +
execution, on minus off); a 10,000-task publish issues about ten statements per
large table, so the function-level setting removes that per-statement cost
without changing the database or cluster `jit` setting.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e3b7c9a1d4f2"
down_revision: str | Sequence[str] | None = "c8e4a17b93d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SELECT = """
SELECT p.oid::regprocedure AS sig
FROM pg_proc p
WHERE p.proname ~ '^run_list_ask_'
  AND p.pronamespace = 'public'::regnamespace
"""


def _set(attribute: str) -> None:
    """Apply the attribute to every public run_list_ask_* function."""
    op.execute(
        f"""
DO $$
DECLARE f record;
BEGIN
  FOR f IN
    {_SELECT}
  LOOP
    EXECUTE format('ALTER FUNCTION %s {attribute}', f.sig);
  END LOOP;
END
$$;
"""
    )


def upgrade() -> None:
    """Disable JIT on the run_list_ask_* trigger functions."""
    _set("SET jit = off")


def downgrade() -> None:
    """Restore the default JIT setting on the run_list_ask_* functions."""
    _set("RESET jit")
