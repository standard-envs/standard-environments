"""The public site's catalog counts: one row the API recounts after catalog writes."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp


class SiteCounts(Base):
    """Benchmarks and tasks recount after catalog writes; harnesses (the length of
    `GET /agents/catalog`) at API start."""

    __tablename__ = "site_counts"
    __table_args__ = (sa.CheckConstraint("id", name="one_row"),)

    id: Mapped[bool] = mapped_column(
        sa.Boolean, primary_key=True, server_default=sa.true()
    )
    benchmarks: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    tasks: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: NULL until an API process has started against this schema and counted harnesses.
    harnesses: Mapped[int | None] = mapped_column(sa.Integer)
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
    #: The taxonomy version those pairs follow; facet reads use them only on a match.
    facets_taxonomy_version: Mapped[str | None] = mapped_column(sa.Text)
    #: The taxonomy version `benchmark_facet_counts` follows; Zero counts need a match.
    facet_counts_taxonomy_version: Mapped[str | None] = mapped_column(sa.Text)
    #: The taxonomy version `benchmark_facet_summaries` follows; Zero needs a match.
    facet_summaries_taxonomy_version: Mapped[str | None] = mapped_column(sa.Text)
    #: True once `benchmark_facet_viewer_only_counts` has been populated at least once.
    viewer_only_facet_counts_ready: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
