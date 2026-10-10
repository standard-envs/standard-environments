"""GitHub repositories a user connected through the platform's GitHub App."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at
from ge_core.github_app import FULL_NAME_PATTERN
from ge_core.repo_manifest import DEFAULT_MANIFEST_PATH


class GithubInstallationGrant(Base):
    """A user proved, through GitHub's own `/user/installations`, that they may use this
    App installation; the user's token was dropped once that was checked."""

    __tablename__ = "github_installation_grants"
    __table_args__ = (
        sa.CheckConstraint(
            "account_type IN ('User', 'Organization')", name="account_type_known"
        ),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    installation_id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    account_login: Mapped[str] = mapped_column(sa.Text, nullable=False)
    account_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The user's GitHub id from `/user` at connect; ids, unlike logins, never move.
    github_user_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: The repositories GitHub listed for this user in the installation; an org member
    #: may not reach every repository the installation does.
    repository_ids: Mapped[list[int]] = mapped_column(
        sa.ARRAY(sa.BigInteger), nullable=False
    )
    verified_at: Mapped[datetime] = created_at()


class RepoSource(Base):
    """One repository a user connected; the platform reads it with a token minted per
    use for this installation and repository alone."""

    __tablename__ = "repo_sources"
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "github_repo_id", name="one_per_owner"),
        sa.CheckConstraint(
            f"full_name ~ '{FULL_NAME_PATTERN}'", name="full_name_shape"
        ),
        sa.CheckConstraint(
            "char_length(manifest_path) BETWEEN 1 AND 255"
            " AND manifest_path !~ '(^/|\\.\\.)'",
            name="manifest_path_relative",
        ),
        sa.Index("ix_repo_sources_owner_created", "owner_id", "created_at"),
    )

    source_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    installation_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    github_repo_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    full_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    default_branch: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The owner's GitHub id; every read first asks GitHub whether they still may.
    github_user_id: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    manifest_path: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=DEFAULT_MANIFEST_PATH,
        server_default=DEFAULT_MANIFEST_PATH,
    )
    created_at: Mapped[datetime] = created_at()
