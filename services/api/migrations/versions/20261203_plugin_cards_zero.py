"""Store plugin cards and each saved pick's route for Zero. Revision ID:
a4c8f1d27b93."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a4c8f1d27b93"
down_revision = "21667f106a41"
branch_labels = None
depends_on = None

_PICKS = ("plugin_settings", "plugin_role_settings", "user_plugin_picks")


def upgrade() -> None:
    """Add the card table and route flags; the API writes both at its next start."""
    op.create_table(
        "plugin_cards",
        sa.Column("plugin", sa.Text(), primary_key=True),
        sa.Column("launch", sa.Text(), nullable=False),
        sa.Column("card", JSONB, nullable=False),
        sa.Column("version_order", sa.ARRAY(sa.Integer()), nullable=False),
        sa.CheckConstraint(
            "launch IN ('everyone', 'admins', 'off')",
            name=op.f("ck_plugin_cards_launch_known"),
        ),
    )
    # Review finding (also clear the flag on any key change, for an older API's save),
    # shown invalid: only a pre-column API omits the flag, during the one swap that adds
    # it. Nothing reads it until the web read ships, and that release's API start
    # restates each moved flag (`_restate_routes`).
    for table in _PICKS:
        op.add_column(
            table,
            sa.Column(
                "via_gateway", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
        )
    op.execute("""
        CREATE FUNCTION plugin_card_follows_switch() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE plugin_cards SET launch = NEW.launch
                WHERE plugin = NEW.plugin AND launch IS DISTINCT FROM NEW.launch;
            RETURN NULL;
        END;
        $$;
        CREATE TRIGGER plugin_card_follows_switch
        AFTER INSERT OR UPDATE OF launch ON plugin_settings FOR EACH ROW
        EXECUTE FUNCTION plugin_card_follows_switch();

        -- A deleted credential's SET NULL leaves a pick with no route.
        CREATE FUNCTION plugin_pick_lost_key() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.via_gateway := false;
            RETURN NEW;
        END;
        $$;
    """)
    for table in _PICKS:
        op.execute(f"""
            CREATE TRIGGER plugin_pick_lost_key
            BEFORE UPDATE OF credential_id ON {table} FOR EACH ROW
            WHEN (NEW.credential_id IS NULL)
            EXECUTE FUNCTION plugin_pick_lost_key()
        """)


def downgrade() -> None:
    """Drop the stored cards, the route flags and their triggers."""
    for table in _PICKS:
        op.execute(f"DROP TRIGGER plugin_pick_lost_key ON {table}")
        op.drop_column(table, "via_gateway")
    op.execute("DROP TRIGGER plugin_card_follows_switch ON plugin_settings")
    op.execute("DROP FUNCTION plugin_pick_lost_key()")
    op.execute("DROP FUNCTION plugin_card_follows_switch()")
    op.drop_table("plugin_cards")
