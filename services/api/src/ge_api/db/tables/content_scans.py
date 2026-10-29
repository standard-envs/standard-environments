"""Credential verdicts on stored bytes: a digest names fixed bytes, so bytes checked
once under the same scanner rules are never read again for this check."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import PG_DIGEST_REGEX, Base, created_at


class ContentScan(Base):
    """Whether the bytes *digest* names look like a credential under scanner *rules*
    (`secret_scan.scan_rules`); a file whose name has rules of its own gets no row."""

    __tablename__ = "content_scans"
    __table_args__ = (
        # Not `digest_check`: the content-store sweep keeps every column carrying it,
        # and a verdict is no reason to keep the bytes it was reached on.
        sa.CheckConstraint(f"digest ~ '{PG_DIGEST_REGEX}'", name="digest_shape"),
        sa.CheckConstraint("rules ~ '^[a-f0-9]{64}$'", name="rules_shape"),
        sa.CheckConstraint("size_bytes >= 0", name="size_nonnegative"),
    )

    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    rules: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: The size the bytes were read at; an entry declaring another is read again.
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    flagged: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    created_at: Mapped[datetime] = created_at()
