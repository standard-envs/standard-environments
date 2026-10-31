"""Capture repository review contexts and authenticated categorical decisions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4e8b2169a03"
down_revision = "8f2c6a1d9b43"
branch_labels = None
depends_on = None

REVIEW_EVENT_SOURCES = {
    "custom_benchmarks": (
        "UPDATE OF owner_id, visibility, archived_at, deletion_started_at",
        "ge_touch_benchmark_reviews",
    ),
    "custom_benchmark_shares": (
        "INSERT OR UPDATE OF benchmark_id, user_id, can_edit OR DELETE",
        "ge_touch_benchmark_reviews",
    ),
    "run_groups": (
        "UPDATE OF submitted_by, owner_only, custom_benchmark_id",
        "ge_touch_review_group",
    ),
    "run_group_tasks": (
        "INSERT OR UPDATE OF group_id, task_id, review_snapshot OR DELETE",
        "ge_touch_review_group",
    ),
    "human_review_collections": (
        "INSERT OR UPDATE OR DELETE",
        "ge_touch_review_group",
    ),
    "human_review_presentations": ("INSERT OR UPDATE", "ge_touch_review_group"),
}


def upgrade() -> None:
    """Add immutable review history and event-driven readiness invalidation."""
    op.add_column(
        "repo_import_tasks",
        sa.Column(
            "machine_result_role",
            sa.Text(),
            nullable=False,
            server_default="task_score",
        ),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "review_metadata", postgresql.JSONB(none_as_null=True), nullable=True
        ),
    )
    op.add_column(
        "repo_imports", sa.Column("manifest_digest", sa.Text(), nullable=True)
    )
    op.add_column(
        "repo_imports",
        sa.Column(
            "review_settings", postgresql.JSONB(none_as_null=True), nullable=True
        ),
    )
    op.add_column(
        "repo_import_tasks",
        sa.Column(
            "review_snapshot", postgresql.JSONB(none_as_null=True), nullable=True
        ),
    )
    op.add_column(
        "run_group_tasks",
        sa.Column(
            "review_snapshot", postgresql.JSONB(none_as_null=True), nullable=True
        ),
    )
    op.add_column(
        "run_group_tasks",
        sa.Column(
            "review_last_attempted_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "run_group_tasks",
        sa.Column(
            "machine_result_role",
            sa.Text(),
            nullable=False,
            server_default="task_score",
        ),
    )
    op.create_table(
        "run_group_review_events",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(
            ["group_id"], ["run_groups.group_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("group_id"),
    )
    op.execute(
        "INSERT INTO run_group_review_events (group_id) SELECT group_id FROM run_groups"
    )
    op.create_table(
        "human_review_collections",
        sa.Column("collection_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=False),
        sa.Column("contract_digest", sa.Text(), nullable=False),
        sa.Column("renderer_policy_version", sa.Text(), nullable=False),
        sa.Column(
            "contract_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("membership_digest", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("intended_count", sa.Integer(), nullable=False),
        sa.Column("coverage", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "contract_digest IS NULL OR contract_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_human_review_collections_contract_digest_format"),
        ),
        sa.CheckConstraint(
            "membership_digest IS NULL OR membership_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_human_review_collections_membership_digest_format"),
        ),
        sa.CheckConstraint(
            "state IN ('collecting_runs', 'waiting_for_artifacts', "
            "'insufficient_eligible_outputs', 'ready')",
            name=op.f("ck_human_review_collections_state_supported"),
        ),
        sa.CheckConstraint(
            "task_digest IS NULL OR task_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_human_review_collections_task_digest_format"),
        ),
        sa.CheckConstraint(
            "intended_count BETWEEN 1 AND 32",
            name=op.f("ck_human_review_collections_intended_bounded"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["run_groups.group_id"],
            name=op.f("fk_human_review_collections_group_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "task_id"],
            ["run_group_tasks.group_id", "run_group_tasks.task_id"],
            name=op.f("fk_human_review_collections_group_id_task_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "collection_id", name=op.f("pk_human_review_collections")
        ),
        sa.UniqueConstraint(
            "group_id",
            "task_id",
            "renderer_policy_version",
            name=op.f(
                "uq_human_review_collections_group_id_task_id_renderer_policy_version"
            ),
        ),
    )
    op.create_table(
        "human_review_samples",
        sa.Column("sample_id", sa.Uuid(), nullable=False),
        sa.Column("collection_id", sa.Uuid(), nullable=False),
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("trial_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("configuration_digest", sa.Text(), nullable=False),
        sa.Column(
            "configuration", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("prepared_digest", sa.Text(), nullable=False),
        sa.Column("prepared_size", sa.BigInteger(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "configuration_digest IS NULL OR "
            "configuration_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_human_review_samples_configuration_digest_format"),
        ),
        sa.CheckConstraint(
            "prepared_digest IS NULL OR prepared_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_human_review_samples_prepared_digest_format"),
        ),
        sa.CheckConstraint(
            "prepared_size > 0",
            name=op.f("ck_human_review_samples_prepared_size_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["collection_id"],
            ["human_review_collections.collection_id"],
            name=op.f("fk_human_review_samples_collection_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("sample_id", name=op.f("pk_human_review_samples")),
        sa.UniqueConstraint(
            "collection_id",
            "sample_id",
            name=op.f("uq_human_review_samples_collection_id_sample_id"),
        ),
        sa.UniqueConstraint(
            "collection_id",
            "slot_id",
            name=op.f("uq_human_review_samples_collection_id_slot_id"),
        ),
    )
    op.create_table(
        "human_review_presentations",
        sa.Column("presentation_id", sa.Uuid(), nullable=False),
        sa.Column("collection_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_id", sa.Text(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("revealed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "revision >= 0",
            name=op.f("ck_human_review_presentations_revision_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["collection_id"],
            ["human_review_collections.collection_id"],
            name=op.f("fk_human_review_presentations_collection_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["users.user_id"],
            name=op.f("fk_human_review_presentations_reviewer_id"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "presentation_id", name=op.f("pk_human_review_presentations")
        ),
        sa.UniqueConstraint(
            "collection_id",
            "reviewer_id",
            name=op.f("uq_human_review_presentations_collection_id_reviewer_id"),
        ),
        sa.UniqueConstraint(
            "presentation_id",
            "collection_id",
            name=op.f("uq_human_review_presentations_presentation_id_collection_id"),
        ),
    )
    op.create_table(
        "human_review_candidates",
        sa.Column("candidate_id", sa.Uuid(), nullable=False),
        sa.Column("presentation_id", sa.Uuid(), nullable=False),
        sa.Column("collection_id", sa.Uuid(), nullable=False),
        sa.Column("sample_id", sa.Uuid(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "ordinal >= 0", name=op.f("ck_human_review_candidates_ordinal_nonnegative")
        ),
        sa.ForeignKeyConstraint(
            ["collection_id", "sample_id"],
            ["human_review_samples.collection_id", "human_review_samples.sample_id"],
            name=op.f("fk_human_review_candidates_collection_id_sample_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["presentation_id", "collection_id"],
            [
                "human_review_presentations.presentation_id",
                "human_review_presentations.collection_id",
            ],
            name=op.f("fk_human_review_candidates_presentation_id_collection_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "candidate_id", name=op.f("pk_human_review_candidates")
        ),
        sa.UniqueConstraint(
            "presentation_id",
            "candidate_id",
            name=op.f("uq_human_review_candidates_presentation_id_candidate_id"),
        ),
        sa.UniqueConstraint(
            "presentation_id",
            "ordinal",
            name=op.f("uq_human_review_candidates_presentation_id_ordinal"),
        ),
        sa.UniqueConstraint(
            "presentation_id",
            "sample_id",
            name=op.f("uq_human_review_candidates_presentation_id_sample_id"),
        ),
    )
    op.create_table(
        "human_review_decisions",
        sa.Column("presentation_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column(
            "selected_candidate_ids", postgresql.ARRAY(sa.Uuid()), nullable=False
        ),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("request_digest", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(outcome = 'favorite' AND cardinality(selected_candidate_ids) = 1) OR "
            "(outcome = 'tie' AND cardinality(selected_candidate_ids) >= 2) OR "
            "(outcome IN ('none', 'skip') "
            "AND cardinality(selected_candidate_ids) = 0)",
            name=op.f("ck_human_review_decisions_outcome_shape"),
        ),
        sa.CheckConstraint(
            "request_digest IS NULL OR request_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_human_review_decisions_request_digest_format"),
        ),
        sa.CheckConstraint(
            "cardinality(selected_candidate_ids) <= 32",
            name=op.f("ck_human_review_decisions_selection_bounded"),
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) BETWEEN 1 AND 128",
            name=op.f("ck_human_review_decisions_key_bounded"),
        ),
        sa.CheckConstraint(
            "length(notes) <= 16000",
            name=op.f("ck_human_review_decisions_notes_bounded"),
        ),
        sa.CheckConstraint(
            "revision > 0", name=op.f("ck_human_review_decisions_revision_positive")
        ),
        sa.ForeignKeyConstraint(
            ["presentation_id"],
            ["human_review_presentations.presentation_id"],
            name=op.f("fk_human_review_decisions_presentation_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "presentation_id", "revision", name=op.f("pk_human_review_decisions")
        ),
        sa.UniqueConstraint(
            "presentation_id",
            "idempotency_key",
            name=op.f("uq_human_review_decisions_presentation_id_idempotency_key"),
        ),
    )

    op.create_table(
        "human_review_preparations",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("token", sa.Uuid(), nullable=False),
        sa.Column("backend_pid", sa.Integer(), nullable=False),
        sa.Column("backend_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("group_id", "task_id", "policy_version"),
    )
    op.create_index(
        "ix_human_review_preparations_principal_id",
        "human_review_preparations",
        ["principal_id"],
    )
    op.create_table(
        "human_review_read_reservations",
        sa.Column("token", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("backend_pid", sa.Integer(), nullable=False),
        sa.Column("backend_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("token"),
    )
    op.create_index(
        "ix_human_review_read_reservations_principal_id",
        "human_review_read_reservations",
        ["principal_id"],
    )
    _install_triggers()


def _install_triggers() -> None:
    """Enforce immutable evidence, outcome membership and monotonic personal history."""
    op.execute("""
    CREATE FUNCTION ge_initialize_review_event() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN INSERT INTO run_group_review_events (group_id) VALUES (NEW.group_id);
      RETURN NEW; END $$;
    CREATE TRIGGER human_review_group_created AFTER INSERT ON run_groups
      FOR EACH ROW EXECUTE FUNCTION ge_initialize_review_event();
    CREATE FUNCTION ge_human_review_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN
        IF pg_trigger_depth() > 1 THEN RETURN OLD; END IF;
        RAISE EXCEPTION 'human review evidence is immutable' USING ERRCODE = '23514';
      END IF;
      IF TG_TABLE_NAME = 'human_review_collections' THEN
        IF OLD.state <> 'ready' AND (to_jsonb(NEW) -
      ARRAY['state','coverage','membership_digest','updated_at'])
             = (to_jsonb(OLD) -
      ARRAY['state','coverage','membership_digest','updated_at'])
      THEN RETURN NEW; END IF;
      END IF;
      RAISE EXCEPTION 'human review evidence is immutable' USING ERRCODE = '23514';
    END $$;
    CREATE TRIGGER human_review_collection_frozen BEFORE UPDATE OR DELETE ON
      human_review_collections
      FOR EACH ROW EXECUTE FUNCTION ge_human_review_frozen();
    CREATE TRIGGER human_review_sample_frozen BEFORE UPDATE OR DELETE ON
      human_review_samples
      FOR EACH ROW EXECUTE FUNCTION ge_human_review_frozen();
    CREATE TRIGGER human_review_candidate_frozen BEFORE UPDATE OR DELETE ON
      human_review_candidates
      FOR EACH ROW EXECUTE FUNCTION ge_human_review_frozen();
    CREATE FUNCTION ge_human_review_decision_guard() RETURNS trigger LANGUAGE plpgsql
      AS $$
    BEGIN
      IF TG_OP = 'DELETE' AND pg_trigger_depth() > 1 THEN RETURN OLD; END IF;
      IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'human review decisions are append only' USING ERRCODE =
      '23514';
      END IF;
      IF cardinality(NEW.selected_candidate_ids) <> (
        SELECT count(DISTINCT candidate_id) FROM human_review_candidates
        WHERE presentation_id = NEW.presentation_id
          AND candidate_id = ANY(NEW.selected_candidate_ids)
      ) THEN
        RAISE EXCEPTION 'selection is not a distinct presentation member' USING
      ERRCODE = '23514';
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER human_review_decision_guard BEFORE INSERT OR UPDATE OR DELETE
      ON human_review_decisions FOR EACH ROW EXECUTE FUNCTION
      ge_human_review_decision_guard();
    CREATE FUNCTION ge_human_review_presentation_guard() RETURNS trigger LANGUAGE
      plpgsql AS $$
    BEGIN
      IF (to_jsonb(NEW) - ARRAY['revision','revealed_at']) <>
         (to_jsonb(OLD) - ARRAY['revision','revealed_at'])
         OR NEW.revision <> OLD.revision + 1
         OR (OLD.revealed_at IS NOT NULL AND NEW.revealed_at IS DISTINCT FROM
      OLD.revealed_at)
         OR NEW.revealed_at IS NULL
      THEN
        RAISE EXCEPTION 'invalid human review presentation revision' USING ERRCODE =
      '23514';
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER human_review_presentation_guard BEFORE UPDATE ON
      human_review_presentations
      FOR EACH ROW EXECUTE FUNCTION ge_human_review_presentation_guard();
    CREATE FUNCTION ge_touch_job_reviews() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      UPDATE run_group_review_events g SET revision = revision + 1
      WHERE g.group_id IN (
        SELECT group_id FROM run_group_jobs WHERE job_id = NEW.job_id
        UNION SELECT group_id FROM run_group_attempt_executions WHERE job_id =
      NEW.job_id
      ) AND EXISTS (
        SELECT 1 FROM run_group_tasks t WHERE t.group_id = g.group_id AND
      t.review_snapshot IS NOT NULL
      );
      RETURN NEW;
    END $$;
    CREATE TRIGGER human_review_job_changed AFTER UPDATE OF status, output_dir,
      purged_at
      ON job_submissions FOR EACH ROW EXECUTE FUNCTION ge_touch_job_reviews();
    CREATE TRIGGER human_review_phase_published AFTER INSERT OR UPDATE OF output_digest
      ON job_provider_phases FOR EACH ROW EXECUTE FUNCTION ge_touch_job_reviews();
    CREATE TRIGGER human_review_trial_published AFTER INSERT OR UPDATE OF
      artifacts_digest
      ON trials FOR EACH ROW EXECUTE FUNCTION ge_touch_job_reviews();
    CREATE FUNCTION ge_touch_review_group() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE target_groups uuid[];
    BEGIN
      IF TG_TABLE_NAME <> 'human_review_presentations' THEN
        IF TG_OP = 'INSERT' THEN target_groups = ARRAY[NEW.group_id];
        ELSIF TG_OP = 'DELETE' THEN target_groups = ARRAY[OLD.group_id];
        ELSE target_groups = ARRAY[NEW.group_id, OLD.group_id]; END IF;
      ELSE SELECT ARRAY[group_id] INTO target_groups FROM human_review_collections
           WHERE collection_id = NEW.collection_id; END IF;
      UPDATE run_group_review_events SET revision = revision + 1
        WHERE group_id = ANY(target_groups);
      RETURN NULL;
    END $$;
    CREATE FUNCTION ge_touch_benchmark_reviews() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE target_benchmarks uuid[];
    BEGIN
      IF TG_OP = 'INSERT' THEN target_benchmarks = ARRAY[NEW.benchmark_id];
      ELSIF TG_OP = 'DELETE' THEN target_benchmarks = ARRAY[OLD.benchmark_id];
      ELSE target_benchmarks = ARRAY[NEW.benchmark_id, OLD.benchmark_id]; END IF;
      UPDATE run_group_review_events e SET revision = revision + 1
      FROM run_groups g WHERE e.group_id = g.group_id AND
        g.custom_benchmark_id = ANY(target_benchmarks);
      RETURN NULL;
    END $$;
    """)
    for table, (events, function) in REVIEW_EVENT_SOURCES.items():
        op.execute(
            f"CREATE TRIGGER human_review_event_changed AFTER {events} ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        )


def downgrade() -> None:
    """Drop hosted review state while preserving original tasks and run artifacts."""
    for table in REVIEW_EVENT_SOURCES:
        op.execute(f"DROP TRIGGER human_review_event_changed ON {table}")
    for table, trigger in (
        ("job_submissions", "human_review_job_changed"),
        ("job_provider_phases", "human_review_phase_published"),
        ("trials", "human_review_trial_published"),
    ):
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
    for name in (
        "human_review_read_reservations",
        "human_review_preparations",
        "human_review_decisions",
        "human_review_candidates",
        "human_review_presentations",
        "human_review_samples",
        "human_review_collections",
    ):
        op.drop_table(name)
    for name in (
        "ge_human_review_frozen",
        "ge_human_review_decision_guard",
        "ge_human_review_presentation_guard",
        "ge_touch_job_reviews",
        "ge_touch_review_group",
        "ge_touch_benchmark_reviews",
    ):
        op.execute(f"DROP FUNCTION {name}()")
    op.execute("DROP TRIGGER human_review_group_created ON run_groups")
    op.execute("DROP FUNCTION ge_initialize_review_event()")
    op.drop_table("run_group_review_events")
    op.drop_column("run_group_tasks", "machine_result_role")
    op.drop_column("run_group_tasks", "review_last_attempted_at")
    op.drop_column("run_group_tasks", "review_snapshot")
    op.drop_column("repo_import_tasks", "review_snapshot")
    op.drop_column("repo_import_tasks", "machine_result_role")
    op.drop_column("repo_imports", "review_settings")
    op.drop_column("repo_imports", "manifest_digest")
    op.drop_column("tasks", "review_metadata")
