"""Local cost meter -- no LiteLLM proxy behind it.

"Noop" means it mints no virtual keys and talks to no proxy, which is what
metering being stubbed in P0 actually means (SPEC 9). It does not mean the
ceiling is fake: the refusal arithmetic is real, because refusing before a run
starts is our logic rather than LiteLLM's (SPEC 8.7 item 4), and the rule lives
on `SpendCeiling.check` so the local and proxy-backed meters cannot disagree
about what "over budget" means.

Left at its defaults it allows everything, which is the local-development
behaviour SPEC 2 asks for. Set `GE_METER__DEFAULT_BALANCE_USD` and it behaves
like production without a proxy -- useful for exercising the refusal path
without spending money to reach it.

Records are held in memory, so spend does not survive a restart. The durable
version writes `cost_attribution` rows (SPEC 7.1 category B).
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from ge_core.config import MeterSettings
from ge_core.ports.meter import CeilingDecision, CostRecord, SpendCeiling


class NoopCostMeter:
    """`CostMeter` with real ceiling arithmetic and no proxy."""

    def __init__(
        self,
        settings: MeterSettings | None = None,
        *,
        ceilings: dict[str, SpendCeiling] | None = None,
    ) -> None:
        self._settings = settings or MeterSettings()
        self._ceilings = ceilings or {}
        #: Keyed by trial so `record` is idempotent -- a retried ingest must
        #: not double-count spend the user already paid for once.
        self._records: dict[UUID, CostRecord] = {}

    async def ceiling_for(self, user_id: str) -> SpendCeiling:
        existing = self._ceilings.get(user_id)
        if existing is not None:
            return existing
        return SpendCeiling(
            user_id=user_id,
            max_job_usd=self._settings.default_max_job_usd,
            balance_usd=self._settings.default_balance_usd,
        )

    def set_ceiling(self, ceiling: SpendCeiling) -> None:
        """Override a user's limits. The durable meter reads these from a table."""
        self._ceilings[ceiling.user_id] = ceiling

    async def check_ceiling(
        self, *, user_id: str, estimated_usd: float
    ) -> CeilingDecision:
        ceiling = await self.ceiling_for(user_id)
        spent = await self.total_spend(user_id=user_id)
        return ceiling.check(estimated_usd=estimated_usd, spent_usd=spent)

    async def record(self, record: CostRecord) -> None:
        self._records[record.trial_id] = record.model_copy(
            update={"recorded_at": record.recorded_at or datetime.now(UTC)}
        )

    async def total_spend(
        self, *, user_id: str | None = None, job_id: UUID | None = None
    ) -> float:
        return sum(
            record.cost_usd or 0.0
            for record in self._records.values()
            if (user_id is None or record.user_id == user_id)
            and (job_id is None or record.job_id == job_id)
        )
