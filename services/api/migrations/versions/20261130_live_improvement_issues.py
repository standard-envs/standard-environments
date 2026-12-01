"""Wake an open issues list when an issue's state or dismissal reason changes."""

from alembic import op

revision = "e7b3c1d9a4f2"
down_revision = "b7d4e2a9c1f0"
branch_labels = None
depends_on = None

#: Only this revision's added table; shipped live-change registries stay frozen.
# Review finding (wake on `last_seen_at` and `dismissed_at` too) stands: the Zero rows
# these triggers replace moved only the state and the reason on screen, and a regrade's
# dates and verdicts follow the one notice `project_findings` sends per report, where
# `last_seen_at` here would send one per issue and still miss an "improved" verdict.
LIVE_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # The benchmark's subject, not the raising report's: it outlives that report's
    # delete, and a panel follows one subject however many reports raised its issues.
    (
        "improvement_issues",
        "SELECT 'benchmark_analyses:' || COALESCE(r.custom_benchmark_id, r.dataset_id)",
        ("state", "dismissed_reason"),
    ),
)


def _function(table: str, subjects: str) -> str:
    """The table's notify function; its payload names only the issue's benchmark."""
    return f"""
CREATE FUNCTION live_change_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
    subject text;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    FOR subject IN {subjects} LOOP
        IF subject IS NOT NULL THEN
            PERFORM pg_notify('ge_live_changes', subject);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add the issue table's notify function and write/update triggers."""
    for table, subjects, columns in LIVE_TABLES:
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        op.execute(_function(table, subjects))
        op.execute(
            f"""CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_change_{table}()"""
        )
        op.execute(
            f"""CREATE TRIGGER live_change_update AFTER UPDATE ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION live_change_{table}()"""
        )


def downgrade() -> None:
    """Remove this revision's triggers and notify function."""
    for table, _subjects, _columns in LIVE_TABLES:
        op.execute(f"DROP TRIGGER live_change_update ON {table}")
        op.execute(f"DROP TRIGGER live_change_write ON {table}")
        op.execute(f"DROP FUNCTION live_change_{table}()")
