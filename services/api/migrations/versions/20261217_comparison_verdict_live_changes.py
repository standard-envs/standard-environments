"""Notify comparison members and the originating issue when verdicts change."""

from alembic import op

revision = "b87101c4f62e"
down_revision = "879a6b3e4d21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Wake each member's card and the issue list at commit."""
    # A group's delete can cascade after the group is gone. Keep both endpoints
    # from the verdict itself alongside the surviving comparison members.
    op.execute("""
        CREATE FUNCTION live_change_comparison_verdicts() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE subject text;
        BEGIN
            FOR subject IN
                SELECT 'run_group_verdicts:' || members.group_id
                FROM (
                    SELECT g.group_id FROM run_groups g
                    WHERE g.comparison_id IN (OLD.comparison_id, NEW.comparison_id)
                    UNION SELECT OLD.group_id
                    UNION SELECT OLD.baseline_group_id
                    UNION SELECT NEW.group_id
                    UNION SELECT NEW.baseline_group_id
                ) members
                WHERE members.group_id IS NOT NULL
                UNION ALL
                SELECT 'benchmark_analyses:' ||
                       COALESCE(i.custom_benchmark_id, i.dataset_id)
                FROM comparison_origins o
                JOIN improvement_issues i ON i.issue_id = o.issue_id
                WHERE o.comparison_id IN (OLD.comparison_id, NEW.comparison_id)
            LOOP
                PERFORM pg_notify('ge_live_changes', subject);
            END LOOP;
            RETURN NULL;
        END; $$;
    """)
    op.execute("""
        CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON comparison_verdicts
            FOR EACH ROW EXECUTE FUNCTION live_change_comparison_verdicts()
    """)
    # Even a computed_at change can reorder the issue's measured results.
    op.execute("""
        CREATE TRIGGER live_change_update AFTER UPDATE ON comparison_verdicts
            FOR EACH ROW WHEN (OLD.* IS DISTINCT FROM NEW.*)
            EXECUTE FUNCTION live_change_comparison_verdicts()
    """)
    # Deleting the baseline can cascade to the origin before the verdict lookup.
    op.execute("""
        CREATE FUNCTION live_change_comparison_origins() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes',
                'benchmark_analyses:' || COALESCE(i.custom_benchmark_id, i.dataset_id))
            FROM improvement_issues i WHERE i.issue_id = OLD.issue_id;
            RETURN NULL;
        END; $$;
    """)
    op.execute("""
        CREATE TRIGGER live_change_delete AFTER DELETE ON comparison_origins
            FOR EACH ROW WHEN (OLD.issue_id IS NOT NULL)
            EXECUTE FUNCTION live_change_comparison_origins()
    """)


def downgrade() -> None:
    """Remove the comparison notices without changing the stored results."""
    op.execute("DROP TRIGGER live_change_delete ON comparison_origins")
    op.execute("DROP FUNCTION live_change_comparison_origins()")
    op.execute("DROP TRIGGER live_change_update ON comparison_verdicts")
    op.execute("DROP TRIGGER live_change_write ON comparison_verdicts")
    op.execute("DROP FUNCTION live_change_comparison_verdicts()")
