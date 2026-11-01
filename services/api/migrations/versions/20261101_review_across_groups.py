"""Key human-review comparisons by scope (benchmark or owner) and task, in rounds.

Collections are derived, so they are truncated and the worker sweep rebuilds them;
saved presentations or decisions refuse the migration instead of being deleted.
"""

import sqlalchemy as sa
from alembic import op

revision = "a7d3e19c5b42"
down_revision = "e4c7a2f19b63"
branch_labels = None
depends_on = None

_TABLE = "human_review_collections"
_INDEX = "uq_human_review_collections_scope_task_round"
_CHECKS = {
    "has_scope": "custom_benchmark_id IS NOT NULL OR owner_id IS NOT NULL",
    "round_positive": "round_number >= 1",
    "inventory_digest_format": (
        "inventory_digest IS NULL OR inventory_digest ~ '^sha256:[a-f0-9]{64}$'"
    ),
}
_FOREIGN_KEYS = {
    "custom_benchmark_id": ("custom_benchmarks", "benchmark_id"),
    "owner_id": ("users", "user_id"),
    "task_id": ("tasks", "task_id"),
}
_BACKFILL_DEPLOYMENT = """
UPDATE run_groups AS g SET deployment = launched.deployment
FROM (
    SELECT DISTINCT ON (j.group_id) j.group_id, s.deployment
    FROM run_group_jobs AS j JOIN job_submissions AS s ON s.job_id = j.job_id
    ORDER BY j.group_id, j.job_id
) AS launched
WHERE launched.group_id = g.group_id
"""
# Taken before the check and held through the truncate, so a presentation the old API
# is still inserting is either seen by the check or waits until the migration commits.
_LOCK_SAVED_WORK = "LOCK TABLE human_review_presentations IN ACCESS EXCLUSIVE MODE"
_REFUSE_SAVED_WORK = """
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM human_review_presentations) THEN
    RAISE EXCEPTION 'saved human reviews exist; migrate them, do not truncate';
  END IF;
END $$;
"""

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
    """Swap the group key for a scope key with numbered rounds, then rebuild."""
    # Only derived rows may go: a saved presentation or decision fails the migration.
    op.execute(_LOCK_SAVED_WORK)
    op.execute(_REFUSE_SAVED_WORK)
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
    op.add_column(_TABLE, sa.Column("scope_key", sa.Text(), nullable=False))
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
    for column, (table, target) in _FOREIGN_KEYS.items():
        op.create_foreign_key(
            op.f(f"fk_{_TABLE}_{column}"),
            _TABLE,
            table,
            [column],
            [target],
            ondelete="CASCADE",
        )
    for name, condition in _CHECKS.items():
        op.create_check_constraint(op.f(f"ck_{_TABLE}_{name}"), _TABLE, condition)
    op.create_index(
        op.f(_INDEX), _TABLE, ["scope_key", "task_id", "round_number"], unique=True
    )
    ready = (
        f"OLD.state = 'ready' AND NEW.state = 'ready' AND "
        f"(to_jsonb(NEW) - {_READY}) = (to_jsonb(OLD) - {_READY})"
    )
    op.execute(_FROZEN % {"working": _WORKING, "ready_check": ready})
    # Empty for every task, so the sweep rebuilds each truncated review once.
    op.add_column(
        "run_group_tasks",
        sa.Column("review_prepared_at", sa.DateTime(timezone=True), nullable=True),
    )
    # The stack that launched each group: a review scope must outlive a job retag. No
    # default: the old API, live until the deploy, leaves NULL for its jobs' stack.
    op.add_column("run_groups", sa.Column("deployment", sa.Text(), nullable=True))
    op.execute(_BACKFILL_DEPLOYMENT)


def downgrade() -> None:
    """Restore the one-collection-per-group key; derived rows are rebuilt."""
    op.execute(_LOCK_SAVED_WORK)
    op.execute(_REFUSE_SAVED_WORK)
    op.drop_column("run_groups", "deployment")
    op.drop_column("run_group_tasks", "review_prepared_at")
    op.execute(f"TRUNCATE {_TABLE} CASCADE")
    op.drop_index(op.f(_INDEX), table_name=_TABLE)
    for name in _CHECKS:
        op.drop_constraint(op.f(f"ck_{_TABLE}_{name}"), _TABLE, type_="check")
    for column in _FOREIGN_KEYS:
        op.drop_constraint(op.f(f"fk_{_TABLE}_{column}"), _TABLE, type_="foreignkey")
    for column in (
        "artifacts_pending",
        "inventory_digest",
        "round_number",
        "scope_key",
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
