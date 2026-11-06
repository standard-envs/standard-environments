"""Notify the private worker queue when durable CLI listing requests change."""

from alembic import op

revision = "a6d8f2c19e43"
down_revision = "51d4f9a07c32"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Cover SQL and ORM request writes, lease changes, completion and deletion."""
    op.execute("""
        CREATE FUNCTION wake_cli_model_listing() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_worker_queues', 'queue:cli-model-listing');
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER cli_model_listing_insert_delete
        AFTER INSERT OR DELETE ON user_cli_models
        FOR EACH ROW EXECUTE FUNCTION wake_cli_model_listing();
        CREATE TRIGGER cli_model_listing_update
        AFTER UPDATE ON user_cli_models
        FOR EACH ROW WHEN (OLD.requested IS DISTINCT FROM NEW.requested)
        EXECUTE FUNCTION wake_cli_model_listing();
    """)


def downgrade() -> None:
    """Remove notifications while retaining all pending requests and results."""
    op.execute("DROP TRIGGER cli_model_listing_update ON user_cli_models")
    op.execute("DROP TRIGGER cli_model_listing_insert_delete ON user_cli_models")
    op.execute("DROP FUNCTION wake_cli_model_listing()")
