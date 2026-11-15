"""Zero's read grants: which grantee may read each served row, kept in the commit that
changes what decides it, so the replica filters reads without asking the API."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class ZeroReadGrant(Base):
    """One grantee may read one row of one kind (`*` is every active account); a false
    `allow` is one account's deny, which wins over its class's grant."""

    __tablename__ = "zero_read_grants"
    __table_args__ = (
        sa.Index("ix_zero_read_grants_kind_resource", "kind", "resource_id"),
    )
    grantee: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    kind: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    resource_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False), primary_key=True)
    allow: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())


class ZeroGrantee(Base):
    """The grantees an active account reads as: itself, `*` and its class."""

    __tablename__ = "zero_grantees"
    grantee: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)


class ZeroGrantDirty(Base):
    """A subject a write changed, kept until the grant projector in the same commit,
    or the shared reconcile after a commit that bypassed it, settles its grants."""

    __tablename__ = "zero_grant_dirty"
    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(), primary_key=True)
    subject: Mapped[str] = mapped_column(sa.Text)
    xid: Mapped[str] = mapped_column(
        sa.Text, server_default=sa.text("pg_current_xact_id()::text"), index=True
    )


class ZeroGrantCheck(Base):
    """One finished run of the per-account check that every account reads exactly what
    the rule allows; B2's gate reads the latest, which must show 0 mismatches."""

    __tablename__ = "zero_grant_checks"
    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(), primary_key=True)
    deployment: Mapped[str] = mapped_column(sa.Text)
    finished_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    accounts: Mapped[int] = mapped_column(sa.Integer)
    kinds: Mapped[int] = mapped_column(sa.Integer)
    mismatches: Mapped[int] = mapped_column(sa.Integer)
    #: Per kind, [reads granted that the rule refuses, reads allowed with no grant].
    found: Mapped[dict[str, list[int]]] = mapped_column(JSONB)
