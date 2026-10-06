"""Skill2Env private conversion receipts and publication containment."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "2ea34cde8901"
down_revision = "d3f4a7b9c015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Persist conversion identity and guard generated versions at the database."""
    op.add_column("run_purge_previews", sa.Column("owner_id", sa.Text))
    op.create_table(
        "skill2env_sources",
        sa.Column(
            "source_id",
            sa.Uuid,
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "owner_id",
            sa.Text,
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("manifest_digest", sa.Text, nullable=False),
        sa.Column("snapshot", JSONB, nullable=False),
        sa.CheckConstraint(
            "manifest_digest IS NULL OR manifest_digest ~ '^sha256:[0-9a-f]{64}$'",
            name="manifest_digest_format",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_skill2env_sources_owner_id", "skill2env_sources", ["owner_id"])
    op.create_table(
        "skill2env_generations",
        sa.Column(
            "generation_id",
            sa.Uuid,
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "job_id",
            sa.Uuid,
            sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "source_id",
            sa.Uuid,
            sa.ForeignKey("skill2env_sources.source_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "owner_id",
            sa.Text,
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("options", JSONB, nullable=False),
        sa.Column("stage", sa.Text, nullable=False, server_default="queued"),
        sa.Column("candidates", JSONB, nullable=False, server_default="[]"),
        sa.Column("error", sa.Text),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("owner_id", "idempotency_key"),
    )
    op.create_index(
        "ix_skill2env_generations_owner_id", "skill2env_generations", ["owner_id"]
    )
    op.create_table(
        "skill2env_task_origins",
        sa.Column("task_id", sa.Uuid, primary_key=True),
        sa.Column("digest", sa.Text, nullable=False),
        sa.Column(
            "generation_id",
            sa.Uuid,
            sa.ForeignKey("skill2env_generations.generation_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "source_task_id",
            sa.Uuid,
            sa.ForeignKey("tasks.task_id", ondelete="RESTRICT"),
        ),
        sa.Column("evidence_digest", sa.Text),
        sa.Column("validated_at", sa.DateTime(timezone=True)),
        sa.Column("security_approved_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[0-9a-f]{64}$'", name="digest_format"
        ),
        sa.CheckConstraint(
            "evidence_digest IS NULL OR evidence_digest ~ '^sha256:[0-9a-f]{64}$'",
            name="evidence_digest_format",
        ),
        sa.ForeignKeyConstraint(
            ["task_id", "digest"],
            ["tasks.task_id", "tasks.digest"],
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "skill2env_share_requests",
        sa.Column(
            "request_id",
            sa.Uuid,
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column(
            "owner_id",
            sa.Text,
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("task_id", sa.Uuid, nullable=False),
        sa.Column("digest", sa.Text, nullable=False),
        sa.Column(
            "selected_trial_ids", ARRAY(sa.Uuid), nullable=False, server_default="{}"
        ),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["task_id", "digest"],
            ["tasks.task_id", "tasks.digest"],
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("status IN ('pending','withdrawn')", name="status"),
    )
    op.create_index(
        "ix_skill2env_share_requests_task_id", "skill2env_share_requests", ["task_id"]
    )
    op.execute("""
    CREATE FUNCTION guard_skill2env_task() RETURNS trigger
        LANGUAGE plpgsql AS $$
    DECLARE parent skill2env_task_origins; successor tasks; blocked boolean;
    BEGIN
      IF TG_OP = 'INSERT' THEN
        SELECT origin.* INTO parent FROM skill2env_task_origins origin JOIN tasks t
        ON t.task_id=origin.task_id
          WHERE t.digest=NEW.forked_from_digest OR
          (t.org=NEW.org AND t.name=NEW.name AND t.version < NEW.version)
          ORDER BY t.version DESC LIMIT 1;
        IF parent.task_id IS NULL AND NEW.source_draft_revision_id IS NOT NULL THEN
          SELECT origin.* INTO parent FROM skill2env_task_origins origin JOIN
        task_drafts d ON d.base_task_id=origin.task_id
          JOIN draft_revisions r ON r.draft_id=d.draft_id WHERE
        r.revision_id=NEW.source_draft_revision_id LIMIT 1;
        END IF;
        IF parent.task_id IS NOT NULL THEN
          IF NEW.visibility <> 'private' OR NEW.state = 'accepted' THEN RAISE
        EXCEPTION 'Skill2Env publication requires security approval'; END IF;
          INSERT INTO
        skill2env_task_origins(task_id,digest,generation_id,source_task_id)
            VALUES(NEW.task_id,NEW.digest,parent.generation_id,parent.task_id);
        END IF;
      ELSE
        IF NEW.superseded_by_task_id IS DISTINCT FROM OLD.superseded_by_task_id
          AND NEW.superseded_by_task_id IS NOT NULL THEN
          SELECT * INTO parent FROM skill2env_task_origins WHERE task_id=NEW.task_id;
          IF parent.task_id IS NOT NULL THEN
            SELECT * INTO successor FROM tasks
              WHERE task_id=NEW.superseded_by_task_id FOR UPDATE;
            IF successor.visibility <> 'private' OR successor.state = 'accepted' THEN
              RAISE EXCEPTION 'Skill2Env publication requires security approval';
            END IF;
            INSERT INTO skill2env_task_origins
              (task_id,digest,generation_id,source_task_id)
              VALUES(successor.task_id,successor.digest,parent.generation_id,parent.task_id)
              ON CONFLICT(task_id) DO NOTHING;
          END IF;
        END IF;
        SELECT EXISTS(SELECT 1 FROM skill2env_task_origins WHERE task_id=NEW.task_id
        AND security_approved_at IS NULL) INTO blocked;
        IF blocked AND (NEW.visibility <> 'private' OR NEW.state = 'accepted') THEN
        RAISE EXCEPTION 'Skill2Env publication requires security approval'; END IF;
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER trg_skill2env_task AFTER INSERT OR UPDATE ON tasks FOR EACH ROW
        EXECUTE FUNCTION guard_skill2env_task();""")
    op.execute("""
    CREATE FUNCTION guard_skill2env_exposure() RETURNS trigger
        LANGUAGE plpgsql AS $$
    BEGIN
      IF EXISTS(SELECT 1 FROM skill2env_task_origins WHERE task_id=NEW.task_id AND
        security_approved_at IS NULL) THEN
        RAISE EXCEPTION 'Skill2Env publication requires security approval';
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER trg_skill2env_shares BEFORE INSERT OR UPDATE ON task_shares FOR
        EACH ROW EXECUTE FUNCTION guard_skill2env_exposure();
    CREATE TRIGGER trg_skill2env_rfq BEFORE INSERT OR UPDATE ON rfq_submissions FOR
        EACH ROW EXECUTE FUNCTION guard_skill2env_exposure();
    CREATE TRIGGER trg_skill2env_listing BEFORE INSERT OR UPDATE ON listings FOR
        EACH ROW EXECUTE FUNCTION guard_skill2env_exposure();""")


def downgrade() -> None:
    """Refuse to erase conversion records or owner scope; remove an unused schema."""
    tables = (
        "skill2env_sources",
        "skill2env_generations",
        "skill2env_task_origins",
        "skill2env_share_requests",
    )
    bind = op.get_bind()
    op.execute(
        "LOCK TABLE " + ", ".join((*tables, "run_purge_previews"))
        + " IN SHARE ROW EXCLUSIVE MODE"
    )
    if any(
        bind.scalar(sa.text(f"SELECT EXISTS(SELECT 1 FROM {table})"))
        for table in tables
    ) or bind.scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM run_purge_previews WHERE owner_id IS NOT NULL)")
    ):
        raise RuntimeError("cannot downgrade: Skill2Env records or owner-scoped previews exist")
    op.drop_column("run_purge_previews", "owner_id")
    for table, trigger in (
        ("tasks", "trg_skill2env_task"),
        ("task_shares", "trg_skill2env_shares"),
        ("rfq_submissions", "trg_skill2env_rfq"),
        ("listings", "trg_skill2env_listing"),
    ):
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
    op.execute("DROP FUNCTION guard_skill2env_task()")
    op.execute("DROP FUNCTION guard_skill2env_exposure()")
    for table in reversed(tables):
        op.drop_table(table)
