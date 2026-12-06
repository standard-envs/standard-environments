"""The deployment's immutable-by-digest harness display snapshot."""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base

DEPLOYMENT_CATALOG_ID = "deployment"


class HarnessCatalogRow(Base):
    """One catalog, replaced only when its digest changes at release time."""

    __tablename__ = "harness_catalog"

    id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    catalog: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
