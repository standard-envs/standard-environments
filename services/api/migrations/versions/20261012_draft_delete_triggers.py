"""Draft delete: append-only triggers allow DELETE only where `ge.draft_delete` is set
(draft_deletion.py); the draft's own keys check at commit, as RESTRICT cannot defer."""

from alembic import op

revision = "d7e1a9c3b502"
down_revision = "c4e8a1f6d203"
branch_labels = None
depends_on = None

#: Gate history's rule as migration 0900 wrote it, `{delete}` in its DELETE branch.
GATE_HISTORY = """
CREATE OR REPLACE FUNCTION gate_history_immutable_except_promotion() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.task_id IS NOT NULL AND NEW.draft_revision_id IS NOT NULL THEN
      RAISE EXCEPTION 'gate history dual subject requires promotion'
        USING ERRCODE = '23000';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'DELETE' THEN
    {delete}
    RAISE EXCEPTION 'gate history is append-only' USING ERRCODE = '23000';
  END IF;
  IF OLD.task_id IS NULL AND NEW.task_id IS NOT NULL
     AND OLD.history_id = NEW.history_id
     AND OLD.outcome = 'passing'
     AND OLD.draft_revision_id = NEW.draft_revision_id
     AND OLD.digest = NEW.digest
     AND OLD.checked_at IS NOT DISTINCT FROM NEW.checked_at
     AND OLD.outcome IS NOT DISTINCT FROM NEW.outcome
     AND OLD.canary_present IS NOT DISTINCT FROM NEW.canary_present
     AND OLD.schema_valid IS NOT DISTINCT FROM NEW.schema_valid
     AND OLD.quality_check_passed IS NOT DISTINCT FROM NEW.quality_check_passed
     AND OLD.quality_check_notes IS NOT DISTINCT FROM NEW.quality_check_notes
     AND OLD.gate_error IS NOT DISTINCT FROM NEW.gate_error
     AND OLD.gate_error_detail IS NOT DISTINCT FROM NEW.gate_error_detail
     AND OLD.n_rungs IS NOT DISTINCT FROM NEW.n_rungs
     AND OLD.recorded_at IS NOT DISTINCT FROM NEW.recorded_at
     AND EXISTS (
        SELECT 1 FROM tasks AS task
        JOIN draft_revisions AS revision
          ON revision.revision_id = OLD.draft_revision_id
         AND revision.harbor_digest = OLD.digest
         AND revision.manifest_digest = task.archive_digest
        WHERE task.task_id = NEW.task_id
          AND task.source_draft_revision_id = OLD.draft_revision_id
          AND task.digest = OLD.digest
     ) THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'gate history is append-only except exact draft promotion'
    USING ERRCODE = '23000';
END;
$$;
"""
#: The DELETE a draft delete may make: only inside its own transaction.
ALLOWED = "IF current_setting('ge.draft_delete', true) = 'on' THEN RETURN OLD; END IF;"
#: Gate history's child tables, whose triggers run `diagnostics_append_only()` today.
CHILDREN = ("gate_history_rungs", "gate_history_trials")
#: The draft's own keys: (table, name, columns, referenced table, referenced columns).
CYCLE = (
    (
        "draft_revisions",
        "fk_draft_revisions_draft_id",
        ["draft_id"],
        "task_drafts",
        ["draft_id"],
    ),
    (
        "draft_revisions",
        "fk_draft_revisions_parent_same_draft",
        ["draft_id", "parent_revision_id"],
        "draft_revisions",
        ["draft_id", "revision_id"],
    ),
    (
        "task_drafts",
        "fk_task_drafts_current_revision_same_draft",
        ["draft_id", "current_revision_id"],
        "draft_revisions",
        ["draft_id", "revision_id"],
    ),
)


def _rekey(ondelete: str) -> None:
    """Recreate the draft's own keys with `ondelete`, deferred to the commit."""
    for table, name, columns, referred, referred_columns in CYCLE:
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(
            name,
            table,
            referred,
            columns,
            referred_columns,
            ondelete=ondelete,
            deferrable=True,
            initially="DEFERRED",
        )


#: The sealed quality-run rule as migration 0500 wrote it, with `{delete}` before it.
SEALED_QUALITY = """
CREATE OR REPLACE FUNCTION preserve_sealed_draft_quality_run() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN {delete} END IF;
  IF OLD.result_recorded_at IS NOT NULL THEN
    RAISE EXCEPTION 'sealed draft quality run is append-only'
      USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
"""


def upgrade() -> None:
    """Add the draft-delete exception to the revision, gate and quality triggers."""
    _rekey("NO ACTION")
    op.execute(
        "CREATE OR REPLACE FUNCTION reject_draft_revision_mutation() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        f"IF TG_OP = 'DELETE' THEN {ALLOWED} END IF; "
        "RAISE EXCEPTION 'draft revisions are append-only'; END; $$"
    )
    op.execute(GATE_HISTORY.replace("{delete}", ALLOWED))
    op.execute(SEALED_QUALITY.replace("{delete}", ALLOWED))
    op.execute(
        "CREATE FUNCTION diagnostics_append_only_except_draft_delete() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        f"IF TG_OP = 'DELETE' THEN {ALLOWED} END IF; "
        "RAISE EXCEPTION '% is append-only', TG_TABLE_NAME "
        "USING ERRCODE = 'integrity_constraint_violation'; END; $$"
    )
    for table in CHILDREN:
        op.execute(f"DROP TRIGGER trg_{table}_append_only ON {table}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_append_only "
            f"BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW "
            "EXECUTE FUNCTION diagnostics_append_only_except_draft_delete()"
        )


def downgrade() -> None:
    """Refuse every DELETE again, as before this migration."""
    _rekey("RESTRICT")
    for table in CHILDREN:
        op.execute(f"DROP TRIGGER trg_{table}_append_only ON {table}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_append_only "
            f"BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW "
            "EXECUTE FUNCTION diagnostics_append_only()"
        )
    op.execute("DROP FUNCTION diagnostics_append_only_except_draft_delete()")
    op.execute(GATE_HISTORY.replace("{delete}", ""))
    op.execute(SEALED_QUALITY.replace("{delete}", "NULL;"))
    op.execute(
        "CREATE OR REPLACE FUNCTION reject_draft_revision_mutation() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'draft revisions are append-only'; END; $$"
    )
