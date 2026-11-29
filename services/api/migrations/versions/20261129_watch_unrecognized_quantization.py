"""Wake the endpoint list when only a model's rejected-build mark changes.
Revision ID: c3b9e5a17d42. Revises: a7e2c5d9b814."""

from alembic import op

revision = "c3b9e5a17d42"
down_revision = "a7e2c5d9b814"
branch_labels = None
depends_on = None

#: What the `endpoint_models` live trigger watched, as `20261103_live_changes_notify`
#: made it.
WATCHED = (
    "display_name",
    "gateway_alias",
    "loaded",
    "disappeared_at",
    "gateway_detached_at",
    "judge_certified_at",
    "judge_certification_reason",
    "requested_load_options",
    "context_length",
    "declared_quantization",
    "quantization",
    "sampling_reasoning",
    "sampling_temperature",
    "sampling_top_k",
    "sampling_top_p",
)


def _watch(columns: tuple[str, ...]) -> None:
    """Recreate the table's update trigger over `columns`."""
    old = ", ".join(f"OLD.{c}" for c in columns)
    new = ", ".join(f"NEW.{c}" for c in columns)
    op.execute("DROP TRIGGER live_change_update ON endpoint_models")
    op.execute(
        f"""CREATE TRIGGER live_change_update AFTER UPDATE ON endpoint_models
            FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION live_change_endpoint_models()"""
    )


def upgrade() -> None:
    """Watch the mark, which a worker's status read can flip alone."""
    _watch(WATCHED + ("quantization_unrecognized",))


def downgrade() -> None:
    """Stop watching the mark."""
    _watch(WATCHED)
