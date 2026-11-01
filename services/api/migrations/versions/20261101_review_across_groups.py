"""Key human-review comparisons by benchmark (or owner) and task, in rounds.

Production held 24 derived collections and no samples, presentations or decisions
when this was written, so the rows are truncated and the worker sweep rebuilds them.
"""

import sqlalchemy as sa
from alembic import op

revision = "a7d3e19c5b42"
down_revision = "3e9b7c2d5a14"
branch_labels = None
depends_on = None

_TABLE = "human_review_collections"
_SCOPED_INDEXES = {
    "custom_benchmark_id": "uq_human_review_collections_benchmark_task_round",
    "owner_id": "uq_human_review_collections_owner_task_round",
}

_FROZEN = """
CREATE OR REPLACE FUNCTION ge_human_review_frozen() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF pg_trigger_depth() > 1 THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'human review evidence is immutable' USING ERRCODE = '23514';
  END IF;
  IF TG_TABLE_NAME = 'human_review_collections' THEN
    IF OLD.state <> 'ready' AND (to_jsonb(NEW) - %(working)s)
       = (to_jsonb(OLD) - %(working)s) THEN RETURN NEW; END IF;
    IF %(ready_check)s THEN RETURN NEW; END IF;
  END IF;
  RAISE EXCEPTION 'human review evidence is immutable' USING ERRCODE = '23514';
END $$;
"""
_WORKING = (
    "ARRAY['state','coverage','membership_digest','inventory_digest',"
    "'artifacts_pending','intended_count','updated_at','contract_digest',"
    "'contract_snapshot','task_digest']"
)
_READY = (
    "ARRAY['coverage','inventory_digest','artifacts_pending','intended_count',"
    "'updated_at']"
)


def upgrade() -> None:
    """Swap the group key for a benchmark or owner scope with numbered rounds."""
    op.execute(f"TRUNCATE {_TABLE} CASCADE")
    op.drop_constraint(
        "uq_human_review_collections_group_id_task_id", _TABLE, type_="unique"
    )
    op.drop_constraint(
        "fk_human_review_collections_group_id_task_id", _TABLE, type_="foreignkey"
    )
    op.drop_constraint(
        "fk_human_review_collections_group_id", _TABLE, type_="foreignkey"
    )
    op.drop_column(_TABLE, "group_id")
    op.add_column(_TABLE, sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True))
    op.add_column(_TABLE, sa.Column("owner_id", sa.Text(), nullable=True))
    op.add_column(
        _TABLE,
        sa.Column("round_number", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(_TABLE, sa.Column("inventory_digest", sa.Text(), nullable=False))
    op.add_column(
        _TABLE,
        sa.Column(
            "artifacts_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_foreign_key(
        "fk_human_review_collections_custom_benchmark_id",
        _TABLE,
        "custom_benchmarks",
        ["custom_benchmark_id"],
        ["benchmark_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_human_review_collections_owner_id",
        _TABLE,
        "users",
        ["owner_id"],
        ["user_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_human_review_collections_task_id",
        _TABLE,
        "tasks",
        ["task_id"],
        ["task_id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_human_review_collections_one_scope",
        _TABLE,
        "(custom_benchmark_id IS NULL) <> (owner_id IS NULL)",
    )
    op.create_check_constraint(
        "ck_human_review_collections_round_positive", _TABLE, "round_number >= 1"
    )
    op.create_check_constraint(
        "ck_human_review_collections_inventory_digest_format",
        _TABLE,
        "inventory_digest ~ '^sha256:[a-f0-9]{64}$'",
    )
    for column, name in _SCOPED_INDEXES.items():
        op.create_index(
            name,
            _TABLE,
            [column, "task_id", "round_number"],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    ready = (
        f"OLD.state = 'ready' AND NEW.state = 'ready' AND "
        f"(to_jsonb(NEW) - {_READY}) = (to_jsonb(OLD) - {_READY})"
    )
    op.execute(_FROZEN % {"working": _WORKING, "ready_check": ready})


def downgrade() -> None:
    """Restore the one-collection-per-group key; derived rows are rebuilt."""
    op.execute(f"TRUNCATE {_TABLE} CASCADE")
    for name in _SCOPED_INDEXES.values():
        op.drop_index(name, table_name=_TABLE)
    for name in (
        "ck_human_review_collections_one_scope",
        "ck_human_review_collections_round_positive",
        "ck_human_review_collections_inventory_digest_format",
    ):
        op.drop_constraint(name, _TABLE, type_="check")
    for name in (
        "fk_human_review_collections_custom_benchmark_id",
        "fk_human_review_collections_owner_id",
        "fk_human_review_collections_task_id",
    ):
        op.drop_constraint(name, _TABLE, type_="foreignkey")
    for column in (
        "artifacts_pending",
        "inventory_digest",
        "round_number",
        "owner_id",
        "custom_benchmark_id",
    ):
        op.drop_column(_TABLE, column)
    op.add_column(_TABLE, sa.Column("group_id", sa.Uuid(), nullable=False))
    op.create_foreign_key(
        "fk_human_review_collections_group_id",
        _TABLE,
        "run_groups",
        ["group_id"],
        ["group_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_human_review_collections_group_id_task_id",
        _TABLE,
        "run_group_tasks",
        ["group_id", "task_id"],
        ["group_id", "task_id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_human_review_collections_group_id_task_id", _TABLE, ["group_id", "task_id"]
    )
    working = "ARRAY['state','coverage','membership_digest','updated_at']"
    op.execute(_FROZEN % {"working": working, "ready_check": "false"})
