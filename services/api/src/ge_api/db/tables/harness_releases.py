"""Category B: GE's catalog of each harness CLI's releases, synced from npm or
GitHub releases and never deleted from, only withdrawn."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class HarnessReleaseRow(Base):
    """One `(harness, version)`: when it published, and when it stopped being
    offered (deprecated in the registry, or dropped from it)."""

    __tablename__ = "harness_releases"
    __table_args__ = (
        sa.CheckConstraint("length(harness) BETWEEN 1 AND 100", name="harness_bounded"),
        sa.CheckConstraint("length(version) BETWEEN 1 AND 100", name="version_bounded"),
        sa.CheckConstraint("length(source) BETWEEN 1 AND 100", name="source_bounded"),
        sa.Index(
            "ix_harness_releases_harness_published_at",
            "harness",
            sa.text("published_at DESC"),
        ),
    )

    harness: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    version: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    published_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    source: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Set once, on this row's first insert; a re-sync never moves it.
    first_seen_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: The latest sync that listed this release.
    last_seen_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: Deprecated in the registry, or absent from a later sync's body; NULL
    #: while the release is live. A row that becomes live again is cleared.
    withdrawn_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The linux build, `{url, digest, member}` plus `platform_digests` for trial
    #: installers; NULL when none. A held digest never moves: a different one is
    #: refused, and only a platform the row lacks is added.
    artifact: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
