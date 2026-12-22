"""Queue private workflow files for deletion with their trace folder (STA-1207)."""

from collections.abc import Sequence

from alembic import op

revision: str = "e71d462b0f5c"
down_revision: str | None = "c7e3a90d5f18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND = "ck_gateway_call_work_kind"


def upgrade() -> None:
    """Keep both ids after a direct folder delete or a user cascade."""
    op.drop_constraint(op.f(_KIND), "gateway_call_work", type_="check")
    op.create_check_constraint(
        op.f(_KIND),
        "gateway_call_work",
        "kind IN ('delete', 'backfill', 'expiry', 'workflow')",
        postgresql_not_valid=True,
    )
    op.execute("""
        CREATE OR REPLACE FUNCTION trace_folder_deletion_ask() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO gateway_call_work (kind, subject)
            VALUES ('workflow', json_build_array(OLD.owner_id, OLD.folder_id)::text);
            RETURN NULL;
        END; $$;
        CREATE OR REPLACE TRIGGER trace_folder_deletion_ask
        AFTER DELETE ON trace_folders
        FOR EACH ROW EXECUTE FUNCTION trace_folder_deletion_ask();
    """)
    # Release the exclusive lock before scanning the queue.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE gateway_call_work VALIDATE CONSTRAINT {_KIND}")


def downgrade() -> None:
    """Restore the previous constraint, which rejects a downgrade with work pending."""
    op.execute("DROP TRIGGER trace_folder_deletion_ask ON trace_folders")
    op.execute("DROP FUNCTION trace_folder_deletion_ask()")
    op.drop_constraint(op.f(_KIND), "gateway_call_work", type_="check")
    op.create_check_constraint(
        op.f(_KIND), "gateway_call_work", "kind IN ('delete', 'backfill', 'expiry')"
    )
