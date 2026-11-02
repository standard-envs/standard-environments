"""Key human-review rounds by task (org and name) so one review spans its versions.

Existing rounds keep their samples, presentations and decisions: they are renumbered
within their task, and the worker sweep then prepares each task's cross-version round.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c5f2a8e91d36"
down_revision = "a7d3e19c5b42"
branch_labels = None
depends_on = None

_TABLE = "human_review_collections"
_OLD_INDEX = "uq_human_review_collections_scope_task_round"
_INDEX = "uq_human_review_collections_scope_task_name_round"
_TRIGGER = "human_review_collection_frozen"
_BACKFILL_TASK = """
UPDATE human_review_collections AS c SET task_org = t.org, task_name = t.name
FROM tasks AS t WHERE t.task_id = c.task_id
"""
_RENUMBER = """
UPDATE human_review_collections AS c SET round_number = ordered.number
FROM (
    SELECT collection_id, row_number() OVER (
        PARTITION BY scope_key, task_org, task_name
        ORDER BY created_at, round_number, collection_id
    ) AS number
    FROM human_review_collections
) AS ordered
WHERE ordered.collection_id = c.collection_id AND c.round_number <> ordered.number
"""
# Every declared launch is due again, so the sweep prepares each task's new round.
# Review note: the old worker, live until the deploy, may re-stamp these unchanged;
# that strands only a task already launched in two versions, and production held none
# (2026-11-01: every declared task's launches ran one version).
_REPREPARE = """
UPDATE run_group_tasks SET review_prepared_at = NULL
WHERE review_snapshot IS NOT NULL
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
    IF OLD.state = 'ready' AND NEW.state = 'ready' AND
       (to_jsonb(NEW) - %(ready)s) = (to_jsonb(OLD) - %(ready)s)
    THEN RETURN NEW; END IF;
  END IF;
  RAISE EXCEPTION 'human review evidence is immutable' USING ERRCODE = '23514';
END $$;
"""
_SAMPLES = "human_review_samples"
# Review note (PR 1380): only the owner deletes a private version, and other reviewers
# reach it only through a benchmark share the owner granted, so their decisions go with
# the round (owner's call, 2026-11-02). A fork has its own org/name, so its own rounds.
_ROUND_GONE = """
CREATE FUNCTION ge_human_review_round_gone() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  DELETE FROM human_review_collections WHERE collection_id = OLD.collection_id;
  RETURN NULL;
END $$;
CREATE TRIGGER human_review_round_gone AFTER DELETE ON human_review_samples
  FOR EACH ROW EXECUTE FUNCTION ge_human_review_round_gone();
"""
_WORKING = (
    "'state','coverage','membership_digest','inventory_digest',"
    "'artifacts_pending','intended_count','updated_at','contract_digest',"
    "'contract_snapshot','task_digest'"
)
_READY = (
    "ARRAY['coverage','inventory_digest','artifacts_pending','intended_count',"
    "'updated_at']"
)


def _freeze(working: str) -> None:
    """Install the collection guard with *working* as the fields an open round moves."""
    op.execute(_FROZEN % {"working": f"ARRAY[{working}]", "ready": _READY})


def upgrade() -> None:
    """Add the task name to each round, renumber per task, and record shown versions."""
    op.add_column(_TABLE, sa.Column("task_org", sa.Text(), nullable=True))
    op.add_column(_TABLE, sa.Column("task_name", sa.Text(), nullable=True))
    # Rounds are immutable to the app; this one-time rekey writes past their guard.
    op.execute(f"ALTER TABLE {_TABLE} DISABLE TRIGGER {_TRIGGER}")
    op.execute(_BACKFILL_TASK)
    op.drop_index(op.f(_OLD_INDEX), table_name=_TABLE)
    op.execute(_RENUMBER)
    op.execute(f"ALTER TABLE {_TABLE} ENABLE TRIGGER {_TRIGGER}")
    # The old API, live until the deploy, inserts no task name, so its preparations
    # fail this until then; they leave their groups due and the sweep repeats them.
    op.alter_column(_TABLE, "task_org", nullable=False)
    op.alter_column(_TABLE, "task_name", nullable=False)
    op.create_index(
        op.f(_INDEX),
        _TABLE,
        ["scope_key", "task_org", "task_name", "round_number"],
        unique=True,
    )
    # An open round re-points at the newest launch's version as later versions join.
    _freeze(_WORKING + ",'task_id'")
    op.add_column(
        "human_review_decisions",
        sa.Column(
            "shown_task_ids",
            postgresql.ARRAY(sa.Uuid()),
            nullable=False,
            server_default="{}",
        ),
    )
    # A round frozen with a run whose slot goes (its version or group deleted) goes
    # whole, since it can no longer show what it froze.
    op.create_index(op.f("ix_human_review_samples_slot_id"), _SAMPLES, ["slot_id"])
    # Review note (PR 1380): no sample lacks its slot, so the key validates. Before this
    # change a slot goes only with its version or benchmark, which drop its round in the
    # same transaction; production held 0 such samples of 14 (2026-11-02).
    op.create_foreign_key(
        op.f("fk_human_review_samples_slot_id"),
        _SAMPLES,
        "run_group_attempt_slots",
        ["slot_id"],
        ["slot_id"],
        ondelete="CASCADE",
    )
    op.execute(_ROUND_GONE)
    op.execute(_REPREPARE)


def downgrade() -> None:
    """Return to one round sequence per task version; numbers stay unique in each."""
    op.execute(f"DROP TRIGGER human_review_round_gone ON {_SAMPLES}")
    op.execute("DROP FUNCTION ge_human_review_round_gone()")
    op.drop_constraint(
        op.f("fk_human_review_samples_slot_id"), _SAMPLES, type_="foreignkey"
    )
    op.drop_index(op.f("ix_human_review_samples_slot_id"), table_name=_SAMPLES)
    op.drop_column("human_review_decisions", "shown_task_ids")
    _freeze(_WORKING)
    op.drop_index(op.f(_INDEX), table_name=_TABLE)
    op.create_index(
        op.f(_OLD_INDEX), _TABLE, ["scope_key", "task_id", "round_number"], unique=True
    )
    op.drop_column(_TABLE, "task_name")
    op.drop_column(_TABLE, "task_org")
    op.execute(_REPREPARE)
