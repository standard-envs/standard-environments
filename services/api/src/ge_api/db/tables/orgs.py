"""Organizations: who may publish tasks under an `org` in `org/name`."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class Org(Base):
    """An org name, claimed by whoever first published or drafted under it."""

    __tablename__ = "orgs"
    __table_args__ = (sa.CheckConstraint("char_length(name) > 0", name="name_present"),)

    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(sa.Text)
    #: A GitHub Organization login; every user whose grant names it is a member.
    github_login: Mapped[str | None] = mapped_column(sa.Text)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class OrgMember(Base):
    """One user's membership of one org; an owner may add and remove members."""

    __tablename__ = "org_members"
    __table_args__ = (
        sa.CheckConstraint("role IN ('owner', 'member')", name="role_known"),
        sa.Index("ix_org_members_user", "user_id"),
    )

    org: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("orgs.name", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="member")
    added_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    added_at: Mapped[datetime] = created_at()
