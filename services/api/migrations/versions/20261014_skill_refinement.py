"""Evidence-backed skill refinement jobs and private revision adoption."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d912f46ac830"
down_revision = "5e7a1c2d9b40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add refinement state without changing existing prompt approval semantics."""
    op.add_column("custom_benchmarks", sa.Column("deletion_started_at", sa.DateTime(timezone=True), nullable=True))
    for table in ("skill_overlays", "analyses", "trials", "run_groups"):
        op.add_column(table, sa.Column("owner_only", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.drop_constraint(op.f("ck_analyses_target_kind_known"), "analyses", type_="check")
    op.create_check_constraint("target_kind_known", "analyses", "target_kind IN ('round','run_group','jobs','comparison','refinement')")
    op.alter_column("task_qa_proposals", "turn_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column("analyses", sa.Column("skill_overlay_id", sa.Uuid(), sa.ForeignKey("skill_overlays.overlay_id")))
    op.create_table(
        "skill_refinements",
        sa.Column("refinement_id", sa.Uuid(), primary_key=True),
        sa.Column("session_id", sa.Uuid(), sa.ForeignKey("task_qa_sessions.session_id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("parent_id", sa.Uuid(), sa.ForeignKey("skill_refinements.refinement_id")),
        sa.Column("target", postgresql.JSONB(), nullable=False),
        sa.Column("context", postgresql.JSONB(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("base_overlay_id", sa.Uuid(), sa.ForeignKey("skill_overlays.overlay_id"), nullable=False),
        sa.Column("candidate_overlay_id", sa.Uuid(), sa.ForeignKey("skill_overlays.overlay_id")),
        sa.Column("packet_digest", sa.Text()),
        sa.Column("inputs_digest", sa.Text()),
        sa.Column("analysis_id", sa.Uuid(), sa.ForeignKey("analyses.analysis_id")),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("task_qa_proposals.proposal_id")),
        sa.Column("candidate", postgresql.JSONB(), nullable=False),
        sa.Column("feedback", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("session_id", "request_id"),
        sa.CheckConstraint("packet_digest IS NULL OR packet_digest ~ '^sha256:[a-f0-9]{64}$'", name="packet_digest_format"),
        sa.CheckConstraint("inputs_digest IS NULL OR inputs_digest ~ '^sha256:[a-f0-9]{64}$'", name="inputs_digest_format"),
    )
    op.create_index("ix_skill_refinements_session_id", "skill_refinements", ["session_id"])
    op.create_table(
        "skill_activations",
        sa.Column("owner_id", sa.Text(), sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("target_key", sa.Text(), primary_key=True),
        sa.Column("refinement_id", sa.Uuid(), sa.ForeignKey("skill_refinements.refinement_id", ondelete="SET NULL")),
        sa.Column("history", postgresql.JSONB(), nullable=False),
    )


def downgrade() -> None:
    """Refuse lossy downgrade while retained refinement executions exist."""
    count = op.get_bind().execute(sa.text("SELECT (SELECT count(*) FROM custom_benchmarks WHERE deletion_started_at IS NOT NULL) + (SELECT count(*) FROM analyses WHERE target_kind = 'refinement' OR skill_overlay_id IS NOT NULL) + (SELECT count(*) FROM skill_refinements) + (SELECT count(*) FROM skill_overlays WHERE owner_only) + (SELECT count(*) FROM trials WHERE owner_only) + (SELECT count(*) FROM run_groups WHERE owner_only) + (SELECT count(*) FROM analyses WHERE owner_only) + (SELECT count(*) FROM job_submissions WHERE harbor_job_config->'skill_overlay'->>'owner_only' = 'true' OR harbor_job_config->>'owner_only' = 'true')")).scalar_one()
    if count:
        raise RuntimeError("Retained refinement executions require the refinement schema")
    for table in ("skill_overlays", "analyses", "trials", "run_groups"):
        op.drop_column(table, "owner_only")
    op.drop_column("custom_benchmarks", "deletion_started_at")
    op.drop_table("skill_activations")
    op.drop_table("skill_refinements")
    op.alter_column("task_qa_proposals", "turn_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("analyses", "skill_overlay_id")
    op.drop_constraint(op.f("ck_analyses_target_kind_known"), "analyses", type_="check")
    op.create_check_constraint("target_kind_known", "analyses", "target_kind IN ('round','run_group','jobs','comparison')")
