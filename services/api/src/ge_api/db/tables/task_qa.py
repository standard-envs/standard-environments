"""Private conversational plugin sessions, durable turns and approved proposals."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, current_deployment, digest_check
from ge_api.db.base import created_at as timestamp_column
from ge_core.conversation_tools import DEFAULT_PLUGIN

#: A proposal's kinds: a reviewable prompt change, or a benchmark list a chat showed.
PROMPT_PROPOSAL = "prompt"
BENCHMARK_PICKS = "benchmark_picks"


class TaskQaSession(Base):
    """A private conversation and its fenced, resumable harness process."""

    __tablename__ = "task_qa_sessions"
    __table_args__ = (
        digest_check("checkpoint_digest"),
        sa.Index(
            "ix_task_qa_sessions_look_at",
            "look_at",
            postgresql_where=sa.text("look_at IS NOT NULL"),
        ),
    )

    session_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(sa.ForeignKey("users.user_id"), index=True)
    plugin: Mapped[str] = mapped_column(
        sa.Text, default=DEFAULT_PLUGIN, server_default=DEFAULT_PLUGIN
    )
    benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE")
    )
    #: What this chat built; unlike `benchmark_id`, its delete leaves the chat.
    built_benchmark_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(sa.Text, default="Task QA")
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    command_revision: Mapped[int] = mapped_column(
        sa.BigInteger, default=1, server_default="1"
    )
    context_revision: Mapped[int] = mapped_column(default=1)
    plugin_version: Mapped[str] = mapped_column(sa.Text)
    skill_text: Mapped[str] = mapped_column(sa.Text, default="")
    agent: Mapped[str] = mapped_column(sa.Text, default="codex")
    model: Mapped[str] = mapped_column(sa.Text)
    effort: Mapped[str | None] = mapped_column(sa.Text)
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL")
    )
    deployment: Mapped[str] = mapped_column(sa.Text, default=current_deployment)
    status: Mapped[str] = mapped_column(sa.Text, default="idle", index=True)
    generation: Mapped[int] = mapped_column(default=0)
    execution: Mapped[str | None] = mapped_column(sa.Text)
    #: When this session's workflow must next look at it; NULL when nothing is due.
    look_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    token_hash: Mapped[str | None] = mapped_column(sa.Text)
    execution_ended_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    thread_id: Mapped[str | None] = mapped_column(sa.Text)
    checkpoint_digest: Mapped[str | None] = mapped_column(sa.Text)
    token_totals: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict)
    artifacts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    next_sequence: Mapped[int] = mapped_column(sa.BigInteger, default=1)
    error: Mapped[str | None] = mapped_column(sa.Text)
    #: The owner's organization when its latest execution was queued, which that
    #: execution is charged to; NULL for sessions from before the launch gate.
    organization_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("organizations.organization_id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = timestamp_column()
    updated_at: Mapped[datetime] = timestamp_column()


class TaskQaTurn(Base):
    """An idempotent user message with immutable evidence scope and completion."""

    __tablename__ = "task_qa_turns"
    __table_args__ = (sa.UniqueConstraint("session_id", "request_id"),)

    turn_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("task_qa_sessions.session_id", ondelete="CASCADE"), index=True
    )
    request_id: Mapped[UUID] = mapped_column(sa.Uuid)
    message: Mapped[str] = mapped_column(sa.Text)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    context_revision: Mapped[int] = mapped_column()
    status: Mapped[str] = mapped_column(sa.Text, default="queued")
    answer: Mapped[str] = mapped_column(sa.Text, default="")
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    interrupt_requested: Mapped[bool] = mapped_column(default=False)
    feedback: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = timestamp_column()


class TaskQaEvent(Base):
    """Ordered, replayable conversation events independent of browser connections."""

    __tablename__ = "task_qa_events"
    __table_args__ = (sa.UniqueConstraint("session_id", "event_id"),)

    session_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("task_qa_sessions.session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    sequence: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    event_id: Mapped[UUID] = mapped_column(sa.Uuid)
    turn_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("task_qa_turns.turn_id"))
    kind: Mapped[str] = mapped_column(sa.Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = timestamp_column()


class TaskQaProposal(Base):
    """A reviewable prompt change bound to the exact base bytes and experiment, or by
    `kind` a builder chat's benchmark list."""

    __tablename__ = "task_qa_proposals"
    __table_args__ = (sa.UniqueConstraint("turn_id", "request_id"),)

    proposal_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("task_qa_sessions.session_id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("task_qa_turns.turn_id"))
    request_id: Mapped[UUID] = mapped_column(sa.Uuid)
    # Review (PR 1331): no CHECK or enum. The two writers pass these constants, and no
    # request or model text reaches this column.
    kind: Mapped[str] = mapped_column(
        sa.Text, default=PROMPT_PROPOSAL, server_default=PROMPT_PROPOSAL
    )
    rationale: Mapped[str] = mapped_column(sa.Text)
    changes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    experiment: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(sa.Text, default="proposed")
    approved_by: Mapped[str | None] = mapped_column(sa.ForeignKey("users.user_id"))
    approved_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamp_column()
