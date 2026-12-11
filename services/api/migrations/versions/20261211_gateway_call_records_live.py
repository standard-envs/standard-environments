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
_CHECK_VALID = "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"
_TRIGGERS: tuple[tuple[str, str, str, str], ...] = (
    (
        "live_change_gateway_call_records_insert",
        "AFTER INSERT",
        "NEW TABLE AS inserted",
        "SELECT user_id FROM inserted",
    ),
    (
        "live_change_gateway_call_records_update",
        "AFTER UPDATE",
        "OLD TABLE AS old_rows NEW TABLE AS new_rows",
        "SELECT user_id FROM new_rows UNION SELECT user_id FROM old_rows",
    ),
    (
        "live_change_gateway_call_records_delete",
        "AFTER DELETE",
        "OLD TABLE AS deleted",
        "SELECT user_id FROM deleted",
    ),
)


def upgrade() -> None:
    """Create the keyset index concurrently and install statement notify triggers."""
    with op.get_context().autocommit_block():
        if not op.get_context().as_sql:
            # bounded: single-row pg_index catalog lookup by index name
            valid = (
                op.get_bind().execute(sa.text(_CHECK_VALID), {"name": _INDEX}).scalar()
            )
            if valid is False:
                op.drop_index(
                    _INDEX,
                    table_name="gateway_call_records",
                    postgresql_concurrently=True,
                )
        op.create_index(
            _INDEX,
            "gateway_call_records",
            ["user_id", "created_at", "object_name"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    for name, event, referencing, owners_sql in _TRIGGERS:
        # bounded: DDL only; defines trigger function and touches no rows.
        op.execute(
            f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN PERFORM pg_notify('ge_live_changes', 'gateway_calls:' || "
            f"changed.user_id) FROM (SELECT DISTINCT user_id FROM ({owners_sql}) AS u "
            "WHERE user_id IS NOT NULL) AS changed; RETURN NULL; END; $$"
        )
        # bounded: DDL only; recreates statement trigger idempotently with no row scan.
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON gateway_call_records")
        op.execute(  # bounded: DDL only
            f"CREATE TRIGGER {name} {event} ON gateway_call_records "
            f"REFERENCING {referencing} FOR EACH STATEMENT EXECUTE FUNCTION {name}()"
        )


def downgrade() -> None:
    """Drop the gateway_call_records notify triggers, functions, and keyset index."""
    for name, _, _, _ in reversed(_TRIGGERS):
        # bounded: DDL only; drops trigger and function and touches no rows.
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON gateway_call_records")
        op.execute(f"DROP FUNCTION IF EXISTS {name}()")  # bounded: DDL only
    # Review (#3857), shown invalid: `test_no_downgrade_commits_part_way` forbids
    # `autocommit_block()` inside `downgrade()`, and no release workflow runs
    # downgrades (CLAUDE.md After merge rule 3; matches 20261119 and 20261205).
    op.drop_index(_INDEX, table_name="gateway_call_records", if_exists=True)
