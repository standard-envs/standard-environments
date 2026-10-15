"""Owned immutable harness source versions; file content lives in shared CAS."""

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class HarnessVersion(Base):
    """An author's source snapshot, retaining its parent and repository provenance."""

    __tablename__ = "harness_versions"
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "name", "digest", "provenance"),
        digest_check("digest"),
        sa.Index(
            "ix_harness_versions_owner_name_created", "owner_id", "name", "created_at"
        ),
    )
    version_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    parent: Mapped[str | None] = mapped_column(sa.Text)
    entrypoint: Mapped[str | None] = mapped_column(sa.Text)
    requirements: Mapped[str | None] = mapped_column(sa.Text)
    source_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    provenance: Mapped[str] = mapped_column(sa.Text, nullable=False)
    upstream_url: Mapped[str | None] = mapped_column(sa.Text)
    upstream_revision: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class HarnessReservation(Base):
    """Durable quota for a save whose CAS write has not been indexed yet."""

    __tablename__ = "harness_reservations"
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "name", "digest", "provenance"),
        digest_check("digest"),
        sa.Index("ix_harness_reservations_owner", "owner_id"),
    )
    reservation_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, default=uuid4
    )
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    provenance: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
