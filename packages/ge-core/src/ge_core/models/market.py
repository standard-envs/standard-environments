"""Marketplace, RFQ, and ledger -- SPEC 7.1 category B.

This is the part Harbor is not building and does not intend to (SPEC 1.5), so
it is modelled entirely on our own terms: normalized columns, real foreign keys,
no jsonb anywhere.

Money is integer cents (`UsdCents`). The one exception in the codebase is
`cost_usd`, which is a float because Harbor's is -- a measurement we inherit,
not an obligation we owe.

The ledger is double-entry from the start even though there is no payment
processor yet. Retrofitting double-entry onto a table of single-sided amounts
means recomputing history you no longer have the inputs for. Adding Stripe
Connect later should be an adapter, not a schema change (SPEC 8.8).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field

from ge_core.models.common import UsdCents


class LicenseKind(StrEnum):
    """What a lab gets when they buy (SPEC 8.1)."""

    EXCLUSIVE = "exclusive"
    NON_EXCLUSIVE = "non_exclusive"
    BENCHMARK_ONLY = "benchmark_only"  # eligible for public suites, SPEC 8.3


class ListingState(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    DELISTED = "delisted"


class Listing(BaseModel):
    """An accepted task offered for sale.

    Sample tasks are listed explicitly rather than derived, because "free
    preview" is a commercial decision the contributor makes per listing --
    deriving it from, say, the first N tasks would give away whichever task
    happened to sort first.
    """

    listing_id: UUID
    task_id: UUID  # -> TaskRecord.task_id (a specific accepted version)
    contributor_id: str  # -> User.user_id
    title: str
    summary: str | None = None
    price_usd_cents: UsdCents
    license: LicenseKind
    sample_task_ids: list[UUID] = Field(default_factory=list)
    domain_tags: frozenset[str] = Field(default_factory=frozenset)
    state: ListingState = ListingState.DRAFT
    published_at: datetime | None = None
    created_at: datetime | None = None


class AccessSource(StrEnum):
    """How a lab came to have access to a task.

    Provenance on the grant, not on a separate audit table -- this is the one
    commerce pattern rl-studio got right (`customer_workspace_task_access.source`)
    and it answers "why can they see this?" without a join (SPEC 8.1).
    """

    PURCHASE = "purchase"
    SAMPLE = "sample"
    RFQ_DELIVERY = "rfq_delivery"


class AccessGrant(BaseModel):
    """Task-granular access for one lab.

    Granular per task rather than per listing because delivery, samples, and
    RFQ fulfilment all produce access at different granularities, and a grant
    that has to be interpreted differently depending on its source is a bug
    waiting for its first edge case.
    """

    grant_id: UUID
    task_id: UUID  # -> TaskRecord.task_id
    lab_id: str  # -> User.user_id, role=lab
    source: AccessSource
    listing_id: UUID | None = None
    rfq_id: UUID | None = None
    granted_at: datetime | None = None
    revoked_at: datetime | None = None


class RfqState(StrEnum):
    OPEN = "open"
    ACCEPTING = "accepting"
    IN_REVIEW = "in_review"
    FULFILLED = "fulfilled"
    CLOSED = "closed"


class VerificationStandard(BaseModel):
    """The acceptance bar an RFQ attaches to its submissions.

    Explicit and machine-checkable on purpose. "High quality" in a spec
    document is unarguable after the fact; a calibration threshold and a
    required set of criterion kinds are things a submission either meets or
    does not (SPEC 8.2).
    """

    required_criterion_kinds: frozenset[str] = Field(default_factory=frozenset)
    min_calibration_agreement: float | None = Field(default=None, ge=0.0, le=1.0)
    require_golden_trajectory: bool = False
    min_gt_graded_trials: int = 0


class Rfq(BaseModel):
    """A lab's request for tasks (SPEC 8.2)."""

    rfq_id: UUID
    lab_id: str  # -> User.user_id, role=lab
    title: str
    spec_markdown: str
    state: RfqState = RfqState.OPEN
    domain_tags: frozenset[str] = Field(default_factory=frozenset)
    difficulty: str | None = None
    target_volume: int = Field(ge=1)
    price_band_min_usd_cents: UsdCents
    price_band_max_usd_cents: UsdCents
    verification: VerificationStandard = Field(default_factory=VerificationStandard)
    required_app_slugs: frozenset[str] = Field(default_factory=frozenset)
    deadline: datetime | None = None
    created_at: datetime | None = None


class RfqSubmissionState(StrEnum):
    CLAIMED = "claimed"  # slot held, nothing submitted yet
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


class RfqSubmission(BaseModel):
    """A contributor's claim on, and delivery against, an RFQ slot.

    Claiming is a distinct state from submitting so target volume can be
    reserved -- without it, ten contributors build the same task and nine waste
    metered runs they paid for themselves (SPEC 5.5).

    Review runs through the ordinary pipeline; `submission_id` points at it
    rather than duplicating review state here.
    """

    rfq_submission_id: UUID
    rfq_id: UUID  # -> Rfq.rfq_id
    contributor_id: str  # -> User.user_id
    task_id: UUID | None = None  # -> TaskRecord.task_id, null while only claimed
    submission_id: UUID | None = None  # -> Submission.submission_id
    state: RfqSubmissionState = RfqSubmissionState.CLAIMED
    agreed_price_usd_cents: UsdCents | None = None
    claimed_at: datetime | None = None
    delivered_at: datetime | None = None


class LedgerEntryKind(StrEnum):
    PURCHASE = "purchase"
    RFQ_ACCEPTANCE = "rfq_acceptance"
    CONTRIBUTOR_CREDIT = "contributor_credit"
    PLATFORM_FEE = "platform_fee"
    PAYOUT = "payout"  # stub until a processor exists


class LedgerEntry(BaseModel):
    """One double-entry event.

    Accounts are opaque strings (`user:<user_id>`, `platform:fees`,
    `external:stripe`) so a new account type never needs a migration. Split
    percentages that produce these entries are config, not code (SPEC 8.8).

    Entries are append-only. A correction is a reversing entry, never an edit --
    that is the property that makes the ledger auditable at all.
    """

    entry_id: UUID
    kind: LedgerEntryKind
    amount_usd_cents: UsdCents
    debit_account: str
    credit_account: str
    #: Groups the entries of one economic event, so a purchase's payment, fee,
    #: and contributor credit can be read (and reversed) together.
    transaction_id: UUID
    ref_type: str | None = None  # "listing", "rfq_submission", "trial"
    ref_id: UUID | None = None
    memo: str | None = None
    occurred_at: datetime | None = None
    reverses_entry_id: UUID | None = None
