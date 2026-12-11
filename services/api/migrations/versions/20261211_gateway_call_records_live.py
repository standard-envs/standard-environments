"""Add (user_id, created_at, object_name) keyset index and statement-level
ge_live_changes triggers on gateway_call_records (STA-774)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e4c81b9a2f07"
down_revision = "d3e0b6d02a41"
branch_labels = None
depends_on = None

_INDEX = "ix_gateway_call_records_user_created_object"
_TRIGGERS: tuple[tuple[str, str, str, str], ...] = (
    ("live_change_gateway_call_records_insert", "AFTER INSERT", "NEW", "inserted"),
    ("live_change_gateway_call_records_delete", "AFTER DELETE", "OLD", "deleted"),
)


def upgrade() -> None:
    """Create the keyset index concurrently and install statement notify triggers."""
    with op.get_context().autocommit_block():
        valid = (
            None
            if op.get_context().as_sql
            else op.get_bind()
            .execute(  # bounded: single-row pg_index catalog lookup by index name
                sa.text(
                    "SELECT indisvalid FROM pg_index "
                    "WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": _INDEX},
            )
            .scalar()
        )
        if valid is False:
            op.drop_index(
                _INDEX, table_name="gateway_call_records", postgresql_concurrently=True
            )
        op.create_index(
            _INDEX,
            "gateway_call_records",
            ["user_id", "created_at", "object_name"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    for name, event, kind, alias in _TRIGGERS:
        # bounded: DDL only; defines trigger function and touches no rows.
        op.execute(
            f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN "
            "PERFORM pg_notify('ge_live_changes', 'gateway_calls:' || changed.user_id) "
            f"FROM (SELECT DISTINCT user_id FROM {alias} WHERE user_id IS NOT NULL) "
            "AS changed; RETURN NULL; END; $$"
        )
        # bounded: DDL only; creates statement trigger and touches no rows.
        op.execute(
            f"CREATE TRIGGER {name} {event} ON gateway_call_records "
            f"REFERENCING {kind} TABLE AS {alias} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION {name}()"
        )


def downgrade() -> None:
    """Drop the gateway_call_records notify triggers, functions, and keyset index."""
    for name, _, _, _ in reversed(_TRIGGERS):
        # bounded: DDL only; drops trigger and touches no rows.
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON gateway_call_records")
        # bounded: DDL only; drops function and touches no rows.
        op.execute(f"DROP FUNCTION IF EXISTS {name}()")
    op.drop_index(_INDEX, table_name="gateway_call_records", if_exists=True)
