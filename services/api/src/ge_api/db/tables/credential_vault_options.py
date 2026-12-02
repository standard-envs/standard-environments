"""The current deployment's credential choices and safe display facts."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class CredentialVaultOptions(Base):
    """One deployment-wide credential option and display-fact snapshot."""

    __tablename__ = "credential_vault_options"

    id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    display_facts: Mapped[dict[str, dict[str, Any]]] = mapped_column(
        JSONB, nullable=False
    )
