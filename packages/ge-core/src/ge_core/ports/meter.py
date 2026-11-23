"""Cost metering port.

Harbor reports spend after a job finishes; refusing a job *before* it starts is
ours (SPEC 8.7 item 4). That asymmetry is the whole reason this port exists --
`check_ceiling` is a pre-flight gate, and a caller that runs a job without
passing through it has skipped the only place we can still say no. Reconciling
afterwards is not a substitute: the money is already spent (SPEC 5.5).

CostRecord mirrors Harbor's `JobStats` field names exactly -- `n_input_tokens`,
`n_cache_tokens`, `n_output_tokens`, `cost_usd` -- at trial granularity rather
than job granularity. Harbor already models cost, so D10 extends its accounting
instead of defining a parallel scheme (SPEC D11, 7.1).

Note the money-type split. `cost_usd` is a float because Harbor's is; anything
that settles in the ledger uses integer cents (`ge_core.models.market`). Model
spend is an estimate we inherit, an obligation is an exact amount we owe.

    NoopCostMeter      -> local arithmetic, no proxy   (POC)
    LiteLlmCostMeter   -> virtual key per user/trial   (D10)
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from math import fsum
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel

from ge_core.models.market import CredentialSource


class CostRecord(BaseModel):
    """Spend attributable to one trial.

    Field names are Harbor's `JobStats` names. `n_input_tokens` carries Harbor's
    semantics too: total input *including* cache, not input minus cache.
    """

    trial_id: UUID
    job_id: UUID | None = None
    user_id: str | None = None
    model_name: str | None = None
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    litellm_key: str | None = None  # the virtual key this was attributed through
    #: The vault credential that paid, when a BYO tier did (ticket 101). NULL
    #: for platform-metered spend, which has no user credential. Present on the
    #: port as well as the table because a port and a table that disagree about
    #: a column produce a meter that silently drops the field on the way in.
    credential_id: UUID | None = None
    credential_source: CredentialSource = CredentialSource.UNKNOWN
    recorded_at: datetime | None = None


class SpendCeiling(BaseModel):
    """What a user is allowed to spend.

    `max_job_usd` is the per-run ceiling and `balance_usd` the account balance;
    a job must clear both. `balance_usd = None` means unmetered, which is the
    POC default and also how the free tier browses cached trials (SPEC 5.5).
    """

    user_id: str
    max_job_usd: float | None = None
    balance_usd: float | None = None

    def check(self, *, estimated_usd: float, spent_usd: float = 0.0) -> CeilingDecision:
        """The refusal rule, in one place.

        It lives on the model rather than in an adapter so the local and
        LiteLLM meters cannot drift on the question of what "over budget"
        means -- only on where the numbers come from.
        """
        if self.max_job_usd is not None and estimated_usd > self.max_job_usd:
            return CeilingDecision(
                allowed=False,
                reason=(
                    f"estimated ${estimated_usd:.2f} exceeds the per-job ceiling "
                    f"of ${self.max_job_usd:.2f}"
                ),
                estimated_usd=estimated_usd,
            )

        if self.balance_usd is not None:
            remaining = self.balance_usd - spent_usd
            if estimated_usd > remaining:
                return CeilingDecision(
                    allowed=False,
                    reason=(
                        f"estimated ${estimated_usd:.2f} exceeds the remaining "
                        f"balance of ${remaining:.2f}"
                    ),
                    estimated_usd=estimated_usd,
                    remaining_usd=remaining,
                )
            return CeilingDecision(
                allowed=True, estimated_usd=estimated_usd, remaining_usd=remaining
            )

        return CeilingDecision(allowed=True, estimated_usd=estimated_usd)


class CeilingDecision(BaseModel):
    """The pre-flight verdict.

    A refusal carries its reason because it surfaces to a contributor who is
    about to lose a run -- "over budget" with no number is a support ticket.
    """

    allowed: bool
    estimated_usd: float
    remaining_usd: float | None = None
    reason: str | None = None


@runtime_checkable
class CostMeter(Protocol):
    """Enforces budgets before a run and records spend after it.

    Implementations must treat `check_ceiling` as authoritative and side-effect
    free: it may not reserve, hold, or debit. Reservation belongs to the
    LiteLLM virtual key, which is the only thing that can actually stop spend
    mid-run.
    """

    async def ceiling_for(self, user_id: str) -> SpendCeiling: ...

    async def check_ceiling(
        self, *, user_id: str, estimated_usd: float
    ) -> CeilingDecision:
        """Pre-flight gate. Call this before submitting to a JobRunner."""
        ...

    async def record(self, record: CostRecord) -> None:
        """Attribute settled spend to a trial. Must be idempotent per trial_id."""
        ...

    async def total_spend(
        self, *, user_id: str | None = None, job_id: UUID | None = None
    ) -> float:
        """Spend so far, filtered by user, job, or both."""
        ...


class SpendRefused(Exception):
    """Raised when a run is refused before starting.

    Callers should let this reach the API layer rather than degrading into a
    smaller run -- silently shrinking a lab's job is worse than refusing it.
    """

    def __init__(self, decision: CeilingDecision) -> None:
        self.decision = decision
        super().__init__(decision.reason or "spend ceiling exceeded")


def total_estimated_usd(estimates: Iterable[float | None]) -> float:
    """Sum estimates accurately, keeping Python sum's overflow/nonfinite behavior."""
    values = tuple(estimate if estimate is not None else 0.0 for estimate in estimates)
    try:
        return fsum(values)
    except (OverflowError, ValueError):
        return sum(values)


async def enforce_ceiling(
    meter: CostMeter, *, user_id: str | None, estimated_usd: float
) -> CeilingDecision | None:
    """Run the pre-flight gate, and raise `SpendRefused` if it says no.

    Two callers submit metered work -- a lab's job through `JobService.submit`
    and a validity gate run through `ge_api.services.gate` -- and both have to
    refuse *before* the runner is touched, because Harbor reports spend after
    the fact and this is the last point at which we can still say no (SPEC 5.5,
    8.7 item 4). Written once so the second caller cannot quietly become the
    one that checks a slightly different thing.

    An anonymous submission has no ceiling to check against and returns None:
    identity is what a balance hangs off, and inventing one here would silently
    charge whoever the default happened to be.
    """
    if user_id is None:
        return None
    decision = await meter.check_ceiling(user_id=user_id, estimated_usd=estimated_usd)
    if not decision.allowed:
        raise SpendRefused(decision)
    return decision
