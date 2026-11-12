"""Organizations: who may publish tasks under an `org` in `org/name`."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class Org(Base):
    """An org name, claimed by Create org or a contributor's first task under it."""

    __tablename__ = "orgs"
    __table_args__ = (sa.CheckConstraint("char_length(name) > 0", name="name_present"),)

    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(sa.Text)
    #: The linked GitHub Organization's login, for display; membership keys on the id.
    github_login: Mapped[str | None] = mapped_column(sa.Text)
    #: The App installation on that Organization; logins can be renamed and reused.
    github_installation_id: Mapped[int | None] = mapped_column(sa.BigInteger)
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
    # Review note (PR 811): two roles, held by the `role_known` check and the API's
    # Literal; a shared enum and pg_enum type would add a migration for no new rule.
    role: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="member")
    added_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    added_at: Mapped[datetime] = created_at()
