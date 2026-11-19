"""Hold runs an access-narrowing commit reaches, and store each account's run keys.
Revision ID: 5a1c0e15b7d2."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5a1c0e15b7d2"
down_revision: str | None = "5d3a9e1c7b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# PR 15 is a proof that never merges: it reads the live registries, and PR 16 freezes
# a copy here as `20261114_run_list_rows.py` does.


def upgrade() -> None:
    """Create the tables, install hold triggers, and backfill active viewers."""
    from ge_api.services.run_list_rows import ASK_TABLES, NARROWING, hold_sql

    op.create_table(
        "run_list_holds",
        sa.Column("hold_id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("job_id", sa.Uuid, nullable=False),
        sa.Column(
            "held_in",
            sa.BigInteger,
            nullable=False,
            server_default=sa.text("(pg_current_xact_id()::text::bigint)"),
        ),
        sa.UniqueConstraint("job_id", "held_in"),
    )
    op.create_table(
        "viewer_keys",
        sa.Column("viewer", sa.Text, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
    )
    op.create_index("ix_viewer_keys_key", "viewer_keys", ["key"])
    seeds = {table: sql for table, sql, _columns in ASK_TABLES}
    for table in NARROWING:
        for statement in hold_sql(table, seeds[table]):
            op.execute(statement)
    _backfill_viewer_keys()


def _backfill_viewer_keys() -> None:
    """Seed the replica keys for active accounts that predate this migration."""
    from ge_api.db.tables import User
    from ge_api.services.run_visibility import (
        _assemble_viewer_run_keys,
        _viewer_run_key_plan,
    )
    from ge_core.ports.identity import Principal

    connection = op.get_bind()
    users = connection.execute(
        sa.select(User.user_id, User.role).where(User.is_active.is_(True))
    ).all()
    viewer_keys = sa.table(
        "viewer_keys",
        sa.column("viewer", sa.Text),
        sa.column("key", sa.Text),
    )
    rows = []
    for viewer, role in users:
        principal = Principal(user_id=viewer, role=role)
        keys, readable_query, owned_query, live_query = _viewer_run_key_plan(
            principal, include_filter_keys=True
        )
        readable = (
            set(connection.scalars(readable_query))
            if readable_query is not None
            else set()
        )
        owned = (
            set(connection.scalars(owned_query)) if owned_query is not None else set()
        )
        live = connection.scalars(live_query) if live_query is not None else []
        rows.extend(
            {"viewer": viewer, "key": key}
            for key in _assemble_viewer_run_keys(
                principal, keys, readable, owned, live, include_filter_keys=True
            )
        )
    if rows:
        connection.execute(viewer_keys.insert(), rows)


def downgrade() -> None:
    """Drop the triggers, their functions and both tables."""
    from ge_api.services.run_list_rows import NARROWING

    for table, (events, _columns) in NARROWING.items():
        for event in events:
            op.execute(f"DROP TRIGGER run_list_hold_{event.lower()} ON {table}")
        op.execute(f"DROP FUNCTION run_list_hold_{table}()")
    op.drop_table("viewer_keys")
    op.drop_table("run_list_holds")
