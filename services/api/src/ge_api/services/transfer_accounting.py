"""The transfer measurement and writer supplied to a deployment."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_core.metering.payer import Payer
from ge_core.metering.transfer import TransferKind

#: Default region for control-plane API egress.
DEFAULT_TRANSFER_REGION = "us-east1"


@dataclass(frozen=True, slots=True)
class TransferMeta:
    """Attribution and classification metadata for one metered transfer."""

    user_id: str | None
    organization_id: str | None
    feature: str
    subject_kind: str
    subject_id: str
    transfer_kind: TransferKind | str = TransferKind.API_EGRESS
    direction: str = "egress"
    region: str | None = DEFAULT_TRANSFER_REGION
    payer: Payer = Payer.USER
    event_key: str | None = None


@dataclass(frozen=True, slots=True)
class RecordedTransfer:
    """Outcome of recording one transfer event (`event_id` is None on duplicate key)."""

    event_id: UUID | None
    cost_micros: Decimal | None
    charge_micros: Decimal | None
    posted_cents: int = 0


class TransferAccounting(Protocol):
    """Write a measured transfer and settle it in the caller's transaction."""

    async def __call__(
        self,
        session: AsyncSession,
        meta: TransferMeta,
        n_bytes: int,
        *,
        occurred_at: datetime,
    ) -> RecordedTransfer:
        """Preserve the supplied payer, event key and occurrence time."""
        ...


_policy: ContextVar[TransferAccounting | None] = ContextVar(
    "transfer_accounting", default=None
)


@contextmanager
def transfer_accounting_scope(policy: TransferAccounting | None) -> Iterator[None]:
    """Bind the deployment's writer to this task and its children."""
    token = _policy.set(policy)
    try:
        yield
    finally:
        _policy.reset(token)


def current_transfer_accounting() -> TransferAccounting | None:
    """Return the bound writer or None for the public recorder."""
    return _policy.get()
