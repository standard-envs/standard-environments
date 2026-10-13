"""Private Task QA conversations and replayable runtime state."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e4a9c720b136"
down_revision = "b73f9c14d208"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create session, turn, event and proposal records."""
    op.create_table(
        "task_qa_sessions",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("benchmark_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("context", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("context_revision", sa.Integer(), nullable=False),
        sa.Column("plugin_version", sa.Text(), nullable=False),
        sa.Column("skill_text", sa.Text(), nullable=False),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("effort", sa.Text(), nullable=True),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column("deployment", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("execution", sa.Text(), nullable=True),
        sa.Column("token_hash", sa.Text(), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("thread_id", sa.Text(), nullable=True),
        sa.Column("checkpoint_digest", sa.Text(), nullable=True),
        sa.Column("token_totals", postgresql.JSONB(), nullable=False),
        sa.Column("artifacts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("next_sequence", sa.BigInteger(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "checkpoint_digest IS NULL OR checkpoint_digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_task_qa_sessions_checkpoint_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            ondelete="CASCADE",
            name=op.f("fk_task_qa_sessions_benchmark_id"),
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["user_credentials.credential_id"],
            name=op.f("fk_task_qa_sessions_credential_id"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.user_id"], name=op.f("fk_task_qa_sessions_owner_id")
        ),
        sa.PrimaryKeyConstraint("session_id", name=op.f("pk_task_qa_sessions")),
    )
    op.create_index(
        op.f("ix_task_qa_sessions_status"), "task_qa_sessions", ["status"], unique=False
    )
    op.create_index(
        op.f("ix_task_qa_sessions_owner_id"),
        "task_qa_sessions",
        ["owner_id"],
        unique=False,
    )
    op.create_table(
        "task_qa_turns",
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("context", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("context_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("usage", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("interrupt_requested", sa.Boolean(), nullable=False),
        sa.Column("feedback", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["task_qa_sessions.session_id"],
            name=op.f("fk_task_qa_turns_session_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("turn_id", name=op.f("pk_task_qa_turns")),
        sa.UniqueConstraint(
            "session_id",
            "request_id",
            name=op.f("uq_task_qa_turns_session_id_request_id"),
        ),
    )
    op.create_index(
        op.f("ix_task_qa_turns_session_id"),
        "task_qa_turns",
        ["session_id"],
        unique=False,
    )
    op.create_table(
        "task_qa_events",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["task_qa_sessions.session_id"],
            name=op.f("fk_task_qa_events_session_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["task_qa_turns.turn_id"],
            name=op.f("fk_task_qa_events_turn_id"),
        ),
        sa.PrimaryKeyConstraint(
            "session_id", "sequence", name=op.f("pk_task_qa_events")
        ),
        sa.UniqueConstraint(
            "session_id", "event_id", name=op.f("uq_task_qa_events_session_id_event_id")
        ),
    )
    op.create_table(
        "task_qa_proposals",
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("changes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "experiment", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.Text(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"],
            ["users.user_id"],
            name=op.f("fk_task_qa_proposals_approved_by"),
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["task_qa_sessions.session_id"],
            name=op.f("fk_task_qa_proposals_session_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["task_qa_turns.turn_id"],
            name=op.f("fk_task_qa_proposals_turn_id"),
        ),
        sa.PrimaryKeyConstraint("proposal_id", name=op.f("pk_task_qa_proposals")),
        sa.UniqueConstraint(
            "turn_id",
            "request_id",
            name=op.f("uq_task_qa_proposals_turn_id_request_id"),
        ),
    )
    op.create_index(
        op.f("ix_task_qa_proposals_session_id"),
        "task_qa_proposals",
        ["session_id"],
        unique=False,
    )


def downgrade() -> None:
    """Remove Task QA records in dependency order."""
    op.drop_table("task_qa_proposals")
    op.drop_table("task_qa_events")
    op.drop_table("task_qa_turns")
    op.drop_table("task_qa_sessions")
