"""The public site's listing and the documents zero-cache sends to signed-out pages."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class PublicBenchmark(Base):
    """A published benchmark on the public site: the row is the listing, it is never
    published to Zero, and deleting it takes the page's documents with it."""

    __tablename__ = "public_benchmarks"
    __table_args__ = (
        sa.Index("uq_public_benchmarks_one_listing", sa.text("(true)"), unique=True),
    )

    listing_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"), unique=True
    )
    settings_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("leaderboard_model_settings.id", ondelete="CASCADE")
    )
    listed_by: Mapped[str] = mapped_column(sa.Text)
    listed_at: Mapped[datetime] = created_at()
    #: The last pass that finished; an admin sees a stuck refresh here.
    refreshed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: Each part's build hash, kept here because Zero re-sends a part on any write.
    source_digests: Mapped[dict[str, str]] = mapped_column(
        JSONB, default=dict, server_default=sa.text("'{}'::jsonb")
    )


class PublicBenchmarkPart(Base):
    """One stored document of a listing, the only public table Zero replicates; a
    visitor costs one record row per part, so a page is a few parts, not many rows."""

    __tablename__ = "public_benchmark_parts"

    listing_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("public_benchmarks.listing_id", ondelete="CASCADE"),
        primary_key=True,
    )
    part: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    # Column `value`: Zero's bootstrap refuses publishing a column named content.
    content: Mapped[Any] = mapped_column("value", JSONB)
