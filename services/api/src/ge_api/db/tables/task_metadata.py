"""Generated per-task metadata documents, kept apart from the author's own columns."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class TaskMetadataDocument(Base):
    """One generated metadata document for one exact task version.

    It is never written into `tasks.summary`, which ingest copies from `task.toml`.
    """

    __tablename__ = "task_metadata_documents"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_task_metadata_documents_task",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "instruction_sha256 ~ '^[0-9a-f]{64}$'", name="instruction_sha256_format"
        ),
        digest_check("digest"),
    )
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    instruction_sha256: Mapped[str] = mapped_column(sa.Text)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    generator: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # `updated_at` comes first: the next line rebinds the helper's name in this class.
    updated_at: Mapped[datetime] = created_at()
    created_at: Mapped[datetime] = created_at()
