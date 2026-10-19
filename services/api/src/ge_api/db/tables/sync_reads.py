"""Revocable read grants for the optional Zero replica."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class SyncAuthorizationEpoch(Base):
    """A replicated invalidation barrier for authorization changes."""

    __tablename__ = "sync_authorization_epoch"
    __table_args__ = (sa.CheckConstraint("id = 1", name="singleton"),)
    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    version: Mapped[int] = mapped_column(sa.BigInteger, unique=True)
    enabled: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())


class SyncReadGrant(Base):
    """A server-authorized resource at one permission epoch."""

    __tablename__ = "sync_read_grants"
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    resource_kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    resource_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    epoch: Mapped[int] = mapped_column(sa.BigInteger)
