"""Gateway call records: each person's recording switch, the ask that carries a change
to LiteLLM, and the record index the worker builds from the bucket's notices."""

import sqlalchemy as sa
from alembic import op

revision = "5e2c8a71d4b9"
down_revision = "7e2c9b41d5a3"
branch_labels = None
depends_on = None

#: Asks a switch change writes, beside migration c4f19a7e2d60's (`_ASKS` there).
_ASK = "gateway_sync_record_switch"
_KINDS_BEFORE = "kind IN ('saved_key', 'se_key')"
_KINDS = "kind IN ('saved_key', 'se_key', 'record_switch')"


def _set_kinds(kinds: str) -> None:
    """Replace the ask table's kind check."""
    op.drop_constraint(
        op.f("ck_gateway_sync_asks_kind"), "gateway_sync_asks", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_gateway_sync_asks_kind"), "gateway_sync_asks", kinds
    )


def upgrade() -> None:
    """Everyone starts recorded; nothing is asked for them until they change it."""
    op.add_column(
        "users",
        sa.Column(
            "record_gateway_calls",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )
    _set_kinds(_KINDS)
    # No delete trigger (review 2026-11-10): nothing deletes a users row. A person is
    # deactivated or tombstoned, and 20261109_one_se_key's triggers stop their SE keys.
    op.execute(f"""
        CREATE FUNCTION {_ASK}() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            INSERT INTO gateway_sync_asks (kind, subject)
            VALUES ('record_switch', NEW.user_id);
            RETURN NULL;
        END; $$;
        CREATE TRIGGER {_ASK} AFTER UPDATE OF record_gateway_calls ON users
        FOR EACH ROW
        WHEN (OLD.record_gateway_calls IS DISTINCT FROM NEW.record_gateway_calls)
        EXECUTE FUNCTION {_ASK}();
    """)
    op.create_table(
        "gateway_call_records",
        sa.Column("object_name", sa.Text(), nullable=False),
        sa.Column("call_id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("key_kind", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=True),
        sa.Column("trial_id", sa.Text(), nullable=True),
        sa.Column("saved_key", sa.Text(), nullable=True),
        sa.Column("session", sa.Text(), nullable=True),
        sa.Column("agent", sa.Text(), nullable=True),
        sa.Column("parent_agent", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("provider", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.BigInteger(), nullable=True),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=True),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("object_name", name=op.f("pk_gateway_call_records")),
    )
    op.create_index(
        "ix_gateway_call_records_user_started",
        "gateway_call_records",
        ["user_id", "started_at"],
    )
    op.create_index(
        "ix_gateway_call_records_user_session",
        "gateway_call_records",
        ["user_id", "session"],
    )


def downgrade() -> None:
    """Drop the index and the switch; the GCS objects and LiteLLM's switch
    credentials stay, and a later upgrade starts everyone recorded again."""
    op.drop_table("gateway_call_records")
    op.execute(f"DROP TRIGGER {_ASK} ON users")
    op.execute(f"DROP FUNCTION {_ASK}()")
    op.execute("DELETE FROM gateway_sync_asks WHERE kind = 'record_switch'")
    _set_kinds(_KINDS_BEFORE)
    op.drop_column("users", "record_gateway_calls")
