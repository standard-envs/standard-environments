"""Fork versions whose own edits already hold a newer origin version's files."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class ForkCatchup(Base):
    """A fork line following *origin_digest* from *from_version* on, because an Update
    found that version already holding every change the origin made."""

    __tablename__ = "fork_catchups"
    __table_args__ = (
        digest_check("forked_from_digest"),
        digest_check("origin_digest"),
        sa.CheckConstraint("from_version >= 1", name="from_version_positive"),
    )

    #: The primary key is `task_reads.followed_origin`'s lookup, newest version first.
    org: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    forked_from_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    #: A deleted head's number is reused, so `remove_version` drops rows above the
    #: line's highest surviving version.
    from_version: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    origin_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    caught_up_at: Mapped[datetime] = created_at()
