"""Store credential display health and wake its next transition after commit."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ENUM

revision = "e6a3f9d12c84"
down_revision = "3c7f1a9d5e24"
branch_labels = None
depends_on = None

_DISPLAY_HEALTH = ENUM(
    "valid",
    "expiring_soon",
    "expired",
    "revoked",
    "unsupported",
    "unknown",
    name="credential_display_health",
    create_type=False,
)


def upgrade() -> None:
    """Seed existing rows for repair and recognize writes from older deployments."""
    _DISPLAY_HEALTH.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "user_credentials", sa.Column("display_health", _DISPLAY_HEALTH, nullable=True)
    )
    op.add_column(
        "user_credentials",
        sa.Column("display_unusable_reason", sa.Text(), nullable=True),
    )
    # PostgreSQL's stable fast default seeds old rows without rewriting the table.
    op.add_column(
        "user_credentials",
        sa.Column(
            "display_next_at",
            sa.DateTime(timezone=True),
            nullable=True,
            server_default=sa.func.now(),
        ),
    )
    op.alter_column("user_credentials", "display_next_at", server_default=None)
    op.add_column(
        "user_credentials", sa.Column("display_generation", sa.Uuid(), nullable=True)
    )
    op.create_index(
        "ix_user_credentials_display_next_at",
        "user_credentials",
        ["display_next_at", "credential_id"],
        postgresql_where=sa.text("display_next_at IS NOT NULL"),
    )
    op.execute("""
        -- Older writes clear stale display and wake the deadline worker at commit.
        CREATE FUNCTION credential_display_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            wake boolean := false;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.display_generation IS NULL THEN
                    NEW.display_health := NULL;
                    NEW.display_unusable_reason := NULL;
                    NEW.display_next_at := clock_timestamp();
                END IF;
                wake := NEW.display_next_at IS NOT NULL;
            ELSE
                IF (OLD.provider, OLD.kind, OLD.label, OLD.expires_at, OLD.revoked_at)
                    IS DISTINCT FROM
                    (NEW.provider, NEW.kind, NEW.label, NEW.expires_at, NEW.revoked_at)
                    AND OLD.display_generation IS NOT DISTINCT FROM
                        NEW.display_generation THEN
                    NEW.display_health := NULL;
                    NEW.display_unusable_reason := NULL;
                    NEW.display_next_at := clock_timestamp();
                    wake := true;
                END IF;
                wake := wake OR
                    OLD.display_next_at IS DISTINCT FROM NEW.display_next_at;
            END IF;
            IF wake THEN
                PERFORM pg_notify('ge_live_changes', 'queue:credential-display');
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER credential_display_insert
        BEFORE INSERT ON user_credentials
        FOR EACH ROW EXECUTE FUNCTION credential_display_changed();
        CREATE TRIGGER credential_display_update
        BEFORE UPDATE OF provider, kind, label, expires_at, revoked_at, display_next_at
        ON user_credentials FOR EACH ROW WHEN (
            (OLD.provider, OLD.kind, OLD.label, OLD.expires_at, OLD.revoked_at,
                OLD.display_next_at) IS DISTINCT FROM
            (NEW.provider, NEW.kind, NEW.label, NEW.expires_at, NEW.revoked_at,
                NEW.display_next_at)
        ) EXECUTE FUNCTION credential_display_changed();
    """)


def downgrade() -> None:
    """Remove stored display answers and their repair and deadline notifications."""
    op.execute("DROP TRIGGER credential_display_update ON user_credentials")
    op.execute("DROP TRIGGER credential_display_insert ON user_credentials")
    op.execute("DROP FUNCTION credential_display_changed()")
    op.drop_index("ix_user_credentials_display_next_at", table_name="user_credentials")
    for column in (
        "display_generation",
        "display_next_at",
        "display_unusable_reason",
        "display_health",
    ):
        op.drop_column("user_credentials", column)
    _DISPLAY_HEALTH.drop(op.get_bind(), checkfirst=True)
