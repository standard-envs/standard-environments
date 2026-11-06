"""Durable publication change markers for replica reconciliation."""

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class ZeroPublicationRevision(Base):
    """The last committed generation for a Zero publication."""

    __tablename__ = "zero_publication_revisions"

    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    generation: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
