"""Withdraw a public Analyze answer at commit when a task's case changes (STA-1039)."""

from alembic import op

revision = "7fccea373e13"
down_revision = "f10cb31e7a65"
branch_labels = None
depends_on = None

#: `tasks`' compared fields in revision 1034ad5e001a, then with `case_key`, which the
#: board's history rule reads and the runtime backfill rewrites.
_BEFORE = (
    "task_id, visibility, state, generated_origin, org, name, version, "
    "digest, forked_from_digest"
)
_AFTER = f"{_BEFORE}, case_key"


def _pa_tasks(columns: str) -> str:
    """Revision 1034ad5e001a's `pa_tasks()` body, frozen, comparing *columns*."""
    old = f"SELECT {columns} FROM removed "
    new = f"SELECT {columns} FROM inserted "

    def queue(rows: str) -> str:
        """Only the ids and withdrawal bit leave the transition tables."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, true FROM ({rows}) delta
        CROSS JOIN LATERAL unnest(ARRAY[task_id, md5(digest)::uuid]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;"""

    both = f"({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old})"
    return f"""CREATE OR REPLACE FUNCTION pa_tasks() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(new)}
    ELSIF TG_OP = 'DELETE' THEN {queue(old)}
    ELSE {queue(both)}
    END IF;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""


def upgrade() -> None:
    """Compare `case_key` too, so a case-only update withdraws at commit."""
    # bounded: one function body, no rows read or written.
    op.execute(_pa_tasks(_AFTER))


def downgrade() -> None:
    """Restore the comparison without `case_key`."""
    # bounded: one function body, no rows read or written.
    op.execute(_pa_tasks(_BEFORE))
