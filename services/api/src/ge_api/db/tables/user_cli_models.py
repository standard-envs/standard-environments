"""Category B: each user's model lists per CLI, written by the main VM's listing
sweep from the real CLI and read by the launcher and launch admission."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class UserCliModels(Base):
    """One `(user, harness)`: the models each sign-in sees at each listed version,
    and the listings still requested. Writers merge under `FOR UPDATE`."""

    __tablename__ = "user_cli_models"
    __table_args__ = (
        sa.CheckConstraint("length(harness) BETWEEN 1 AND 100", name="harness_bounded"),
        sa.CheckConstraint(
            "jsonb_typeof(versions) = 'object'", name="versions_is_object"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(requested) = 'array'", name="requested_is_array"
        ),
        # The listing sweep scans only rows with work waiting.
        sa.Index(
            "ix_user_cli_models_pending",
            "updated_at",
            postgresql_where=sa.text("requested <> '[]'::jsonb"),
        ),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    harness: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: `{version: {kind: entry}}`, an entry with the fields ADR-0012 decision 1 lists;
    #: a CLI listed over an API rather than per version keys its one entry `"*"`.
    versions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    #: `[{kind, asked, version, requested_at, claimed_until, attempts}]`.
    requested: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
