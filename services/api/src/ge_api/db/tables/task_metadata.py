"""Generated per-task metadata documents, kept apart from the author's own columns."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


def _prose(path: str) -> str:
    """SQL for a free-text field, folded onto one line."""
    return rf"translate(coalesce(document #>> '{{{path}}}', ''), E'\n\r', '  ')"


def _fact(path: str) -> str:
    """SQL for a field that holds no line break: a word, a number or a JSON list."""
    return f"coalesce(document #>> '{{{path}}}', '')"


#: The fields grep reads, each a line's name and the SQL for its value. A new field is
#: a row here and a migration that rewrites the column.
SEARCH_LINES = (
    ("summary", _prose("judgment,summary")),
    ("deliverable", _prose("judgment,deliverable")),
    ("keywords", _fact("judgment,keywords")),
    ("software", _fact("judgment,software")),
    ("skills", _fact("judgment,skills")),
    ("mcp_servers", "jsonb_path_query_array(document, '$.mcp.servers[*].name')::text"),
    ("mcp_hints", _fact("mcp,hints")),
    ("files", _fact("shape,files_mentioned")),
    ("description", _prose("declared,description")),
    ("tags", _fact("declared,tags")),
    ("difficulty", _fact("declared,difficulty")),
    ("grading", _fact("grading,style")),
    ("metric", _prose("grading,metric")),
    ("internet", _fact("environment,internet")),
    ("language", _fact("judgment,instruction_language")),
    ("compose", _fact("environment,compose")),
    ("gpus", _fact("environment,gpus")),
    ("steps", _fact("shape,steps")),
)
#: One named line per field, so a pattern can hold to a field with `^name:`.
SEARCH_TEXT = r" || E'\n' || ".join(
    f"'{name}: ' || {value}" for name, value in SEARCH_LINES
)


class TaskMetadataDocument(Base):
    """One generated metadata document for one exact task version; it never goes
    into `tasks.summary`, which ingest copies from `task.toml`."""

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
        sa.Index(
            "ix_task_metadata_documents_search_text",
            "search_text",
            postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ),
    )
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    instruction_sha256: Mapped[str] = mapped_column(sa.Text)
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    generator: Mapped[dict[str, Any]] = mapped_column(JSONB)
    #: What grep reads; deferred, since only a catalog search needs it.
    search_text: Mapped[str] = mapped_column(
        sa.Text, sa.Computed(SEARCH_TEXT, persisted=True), deferred=True
    )
    # `updated_at` comes first: the next line rebinds the helper's name in this class.
    updated_at: Mapped[datetime] = created_at()
    created_at: Mapped[datetime] = created_at()


class TaskSearchMcp(Base):
    """Names of MCP servers stored for one exact task version."""

    __tablename__ = "task_search_mcps"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_task_search_mcps_task",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("cardinality(names) > 0", name="names_nonempty"),
    )

    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    names: Mapped[list[str]] = mapped_column(ARRAY(sa.Text))
