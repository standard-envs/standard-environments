"""The MCP server catalogue; each server's source archive lives in shared CAS."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class McpCatalogServer(Base):
    """One catalogue server: its index metadata and the digest of its current source."""

    __tablename__ = "mcp_catalog_servers"
    __table_args__ = (digest_check("digest"),)
    slug: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    group_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    language: Mapped[str] = mapped_column(sa.Text, nullable=False)
    transport: Mapped[str] = mapped_column(sa.Text, nullable=False)
    upstream: Mapped[str | None] = mapped_column(sa.Text)
    version_or_pin: Mapped[str | None] = mapped_column(sa.Text)
    tool_count: Mapped[int | None] = mapped_column(sa.Integer)
    #: Null means the index does not know.
    needs_credentials: Mapped[bool | None] = mapped_column(sa.Boolean)
    description: Mapped[str | None] = mapped_column(sa.Text)
    license: Mapped[str | None] = mapped_column(sa.Text)
    tool_names: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


class McpCatalogVersion(Base):
    """Every archive a server has held, so a saved file link names a known revision."""

    __tablename__ = "mcp_catalog_versions"
    __table_args__ = (digest_check("digest"),)
    slug: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("mcp_catalog_servers.slug"), primary_key=True
    )
    digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    size_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    created_at: Mapped[datetime] = created_at()
