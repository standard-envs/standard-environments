"""Category B -- what model calls cost and who served them (SPEC 5.5).

The double-entry ledger (`ledger_entries`) is a billing build's to map; its table
and append-only trigger stay in the migrations.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, pg_enum
from ge_core.models.market import (
    CredentialSource,
    is_delivery_eligible,
)
from ge_core.models.trial import CostMeasurementSource


class CostAttribution(Base):
    """Settled model spend, attributed to one trial (SPEC 5.5).

    Compute is metered per attempt in `compute_usage_attempts`, not here.

    Primary-keyed on `trial_id` because `CostMeter.record` is required to be
    idempotent per trial, and a primary key is the cheapest way to make that
    true rather than merely intended -- a duplicate LiteLLM webhook becomes a
    conflict the upsert absorbs instead of double-billing a contributor.

    `cost_usd` is a float, matching Harbor's `JobStats`. It is a measurement we
    inherit; everything that settles in the ledger is integer cents. Mixing the
    two is how rounding errors become payout disputes.
    """

    __tablename__ = "cost_attribution"
    __table_args__ = (
        sa.CheckConstraint(
            "cost_usd IS NULL OR cost_usd >= 0", name="cost_non_negative"
        ),
        sa.CheckConstraint(
            "(cost_usd IS NULL) = (cost_measurement_source IS NULL)",
            name="cost_measurement_source_shape",
        ),
        sa.Index("ix_cost_attribution_user_recorded", "user_id", "recorded_at"),
    )

    trial_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        primary_key=True,
    )
    job_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("jobs.job_id", ondelete="SET NULL"), index=True
    )
    user_id: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL")
    )
    model_name: Mapped[str | None] = mapped_column(sa.Text)
    n_input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_cache_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    n_output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: Input tokens written to the provider's cache, priced at the write rate.
    n_cache_write_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cost_usd: Mapped[float | None] = mapped_column(sa.Float)
    cost_measurement_source: Mapped[CostMeasurementSource | None] = mapped_column(
        pg_enum(CostMeasurementSource, "cost_measurement_source")
    )
    #: The virtual key this was attributed through, which is what makes
    #: attribution accurate rather than estimated (D10).
    litellm_key: Mapped[str | None] = mapped_column(sa.Text)
    #: Which vault credential paid, when a BYO tier did (ticket 101).
    #:
    #: NULL for a platform-metered run, which has no user credential -- so this
    #: is not a substitute for `credential_source` and must not be read as one.
    #: It exists because revocation is a timestamp rather than a delete
    #: (`user_credentials`), and that decision is only worth anything if a past
    #: trial can still be joined to the credential that produced it. Without
    #: this column "how was this delivered trajectory produced?" has no query,
    #: and the surviving row is just a row nobody deleted.
    #:
    #: `ON DELETE SET NULL` rather than RESTRICT: credentials cascade from
    #: `users`, and a user erasure request must not be blocked by a cost row.
    #: Losing the link degrades to `credential_source` alone, which still says
    #: BYO and therefore still refuses delivery.
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
        index=True,
    )
    #: Whose credential paid for the model spend (SPEC 5.3c, D14). NOT NULL
    #: with `unknown` as the default, because the default has to be the answer
    #: that refuses delivery: a writer that has not been taught to say must not
    #: be able to produce a row that reads as platform-metered. See
    #: `CredentialSource` for why this is a value rather than a NULL.
    credential_source: Mapped[CredentialSource] = mapped_column(
        pg_enum(CredentialSource, "credential_source"),
        nullable=False,
        server_default=CredentialSource.UNKNOWN.value,
        index=True,
    )
    recorded_at: Mapped[datetime] = created_at()

    @property
    def delivery_eligible(self) -> bool:
        """Whether this row's credential provenance was recorded.

        The read side of exactly the rule `is_delivery_eligible` states, and
        deliberately not a second opinion on it -- this reads the same
        predicate so the cost table and the submission gate cannot drift into
        disagreeing about the same trial. It moved with the 2026-08-26 ruling
        for that reason: `byo_oauth` and `byo_api_key` now read True here.

        **This is not a compensation signal.** It says provenance was
        captured; it says nothing about who should be paid for the run, and no
        payout processor exists to ask (the ledger's `payout` kind is a stub).
        If one is ever built, whether a BYO-funded trial earns the contributor
        anything is a commercial question in its own right and must not be
        answered by reusing this property because the name happens to fit.

        The indexed column plus this property are what make "which trials have
        no recorded provenance" a query rather than an inspection.
        """
        return is_delivery_eligible(self.credential_source)


class JobServingProvider(Base):
    """Calls and tokens for one job, model and serving provider; null is unmeasured."""

    __tablename__ = "job_serving_providers"
    __table_args__ = (
        sa.CheckConstraint("calls >= 0", name="calls_non_negative"),
        sa.CheckConstraint("prompt_tokens >= 0", name="prompt_tokens_non_negative"),
        sa.CheckConstraint(
            "cached_tokens IS NULL OR cached_tokens >= 0",
            name="cached_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "cache_write_tokens IS NULL OR cache_write_tokens >= 0",
            name="cache_write_tokens_non_negative",
        ),
        sa.CheckConstraint("model <> ''", name="model_nonempty"),
        sa.CheckConstraint("provider <> ''", name="provider_nonempty"),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    model: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    provider: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    calls: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: Null when a direct-lane client counted the calls, since it measures no tokens.
    prompt_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cached_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cache_write_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    recorded_at: Mapped[datetime] = created_at()
