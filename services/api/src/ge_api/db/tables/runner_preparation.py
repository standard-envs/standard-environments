"""The control lease selects one runner preparation policy per deployment lane."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class RunnerPreparationPolicy(Base):
    """Shared selection fences worker-local contracts and configured image rotations."""

    __tablename__ = "runner_preparation_policies"

    deployment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    environment: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    preparation_identity: Mapped[str] = mapped_column(sa.Text, nullable=False)
    request_workflow_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    configured_reference: Mapped[str] = mapped_column(sa.Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
