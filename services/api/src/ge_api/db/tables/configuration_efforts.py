"""The effort levels a configuration's runs recorded, one row per digest."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, digest_check


class ConfigurationObservedEfforts(Base):
    """Levels one stored configuration's runs logged, so a display read is one indexed
    lookup, not a scan of trial payloads. Derived: only `efforts` ever changes."""

    __tablename__ = "configuration_observed_efforts"
    __table_args__ = (
        digest_check("config_digest"),
        sa.CheckConstraint("cardinality(efforts) > 0", name="efforts_present"),
    )

    config_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    efforts: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
