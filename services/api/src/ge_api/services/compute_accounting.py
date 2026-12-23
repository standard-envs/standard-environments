"""Process-bound compute pricing, payer and close-accounting policy."""

from __future__ import annotations

from collections.abc import Container, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from ge_core.metering.payer import (
    PAYER_RULE_VERSION,
    AttemptOutcome,
    Payer,
    payer_for,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ge_api.db.tables import ComputeUsageAttempt
    from ge_core.metering.pricing import AttemptShape


@dataclass(frozen=True, slots=True)
class Markup:
    """The markup row prices are shown at."""

    markup_id: UUID
    multiplier: Decimal
    effective_from: date

    def price(self, cents: int) -> int:
        """*cents* at this markup, whole cents half up."""
        return int((cents * self.multiplier).quantize(Decimal(1), ROUND_HALF_UP))


@dataclass(frozen=True, slots=True)
class PayerDecision:
    """Who pays an attempt and which payer rule version decided it."""

    payer: Payer
    rule_version: str


class ComputeAccounting(Protocol):
    """Deployment policy for launch rates, markup, payer and close accounting."""

    async def launch_rates(
        self, session: AsyncSession, shape: AttemptShape, priced_at: datetime
    ) -> tuple[Decimal | None, Decimal | None]:
        """Cost and marked-up charge in micro-dollars per second at the pricing
        instant (`rates_at` or `started_at`); `(None, None)` when unpriced."""
        ...

    async def current_markup(self, session: AsyncSession, today: date) -> Markup | None:
        """The markup row in effect *today*, for the pages of the build that binds
        a policy: nothing in this repository reads it."""
        ...

    def payer_for(
        self, outcome: AttemptOutcome, failure_reason: str | None = None
    ) -> PayerDecision:
        """Who pays an attempt and the rule version stored with its close."""
        ...

    async def record_close_accounting(
        self,
        session: AsyncSession,
        attempt: ComputeUsageAttempt,
        *,
        payer: Payer,
        running_at: datetime | None,
        ended_at: datetime,
        closed_months: Container[str] | None = None,
    ) -> None:
        """Write a winning close's estimate and ledger charge."""
        ...


_policy: ContextVar[ComputeAccounting | None] = ContextVar(
    "compute_accounting", default=None
)


@contextmanager
def compute_accounting_scope(policy: ComputeAccounting | None) -> Iterator[None]:
    """Bind the deployment's policy to this task and its children."""
    token = _policy.set(policy)
    try:
        yield
    finally:
        _policy.reset(token)


def current_compute_accounting() -> ComputeAccounting | None:
    """The bound compute accounting policy, or None for the public default."""
    return _policy.get()


def payer_decision_for(
    outcome: AttemptOutcome, failure_reason: str | None = None
) -> PayerDecision:
    """The bound payer decision, else the public payer rule's decision."""
    policy = _policy.get()
    if policy is not None:
        return policy.payer_for(outcome, failure_reason)
    return PayerDecision(payer_for(outcome, failure_reason), PAYER_RULE_VERSION)
