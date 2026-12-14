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
    COMPUTE_CHARGE = "compute_charge"  # a closed attempt an enrolled organization pays
    TRANSFER_CHARGE = "transfer_charge"  # whole-cent transfer debit from org watermark
    STARTER_GRANT = "starter_grant"  # a personal organization's credit at enrollment
    CREDIT_GRANT = "credit_grant"  # credit the platform funds on purpose, as a pilot's
    TOP_UP = "top_up"
    REFUND = "refund"
    DISPUTE = "dispute"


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


class CredentialSource(StrEnum):
    """Whose credential paid for a trial's model spend (SPEC 5.3c, D14).

    The question this answers is **accounting**: which credential paid for the
    model spend, so a cost row can be attributed and a contributor's own
    subscription is never billed to us. It is *not* delivery eligibility --
    that reading was overturned on 2026-08-26; see
    `DELIVERY_ELIGIBLE_CREDENTIAL_SOURCES`.

    §5.3c lets a contributor authenticate with a subscription they already pay
    for so the barrier to trying the platform is near zero. Combining resources
    that way is the point of the product, not a degraded mode, so what a run
    was paid with says nothing about whether its result can be delivered.

    **The tiers are OAuth-first, per R24.** OAuth is the primary credential
    path for both `codex` and `claude-code` -- it is materially cheaper than
    API keys for Gemini, Claude, and Codex -- and R27 has users supplying both
    an OAuth credential and provider keys for LiteLLM. So the BYO half splits
    on *which of the two the run used*, not on some other axis; naming the
    subscription tier `byo_oauth` rather than `byo_subscription` keeps the
    label pointing at the credential the run actually presented, which is the
    only thing a recorded value can honestly claim.

    **`unknown` is a value, not a NULL.** Every trial this platform backfilled
    from Harbor's corpus output predates the concept, and Harbor's
    `result.json` does not record which credential paid -- so the honest answer
    is "we do not know". It stays ineligible after the 2026-08-26 widening, and
    for a reason that survives it: a run whose provenance was never recorded
    has no receipt chain to stand on, which is a different objection from whose
    card was charged. A NULL would say the same thing while letting every
    `WHERE credential_source <> 'platform'` filter silently miss it, so the
    default is the safe answer rather than the common one.
    """

    #: The owner's keys on our LiteLLM gateway. We meter both spend and compute. The
    #: stored and wire label stays "platform"; renaming it needs a migration.
    OWNER_KEYS = "platform"
    #: The contributor's OAuth token -- a subscription they already pay for.
    #: The primary BYO path (R24). We meter compute only.
    BYO_OAUTH = "byo_oauth"
    #: The contributor's own provider API key (R27), for contributors who
    #: prefer per-token billing. We meter compute only.
    BYO_API_KEY = "byo_api_key"
    #: Provenance not recorded. Backfilled corpus trials, and any writer that
    #: has not been taught to say. Ineligible, deliberately.
    UNKNOWN = "unknown"


#: The credential tiers a delivered trial may have run under.
#:
#: **Eligibility is a property of the receipt chain, never of the credential
#: source.** What makes a result deliverable is that we observed and attested
#: how it was produced -- a passing gate, exact append-only `GateHistory`
#: evidence, and `host_attested` filesystem receipts (R4b) -- not whose card
#: paid for the model tokens. Those are answers to two different questions, and
#: this constant used to conflate them.
#:
#: **Principal ruling, 2026-08-26**, overturning the platform-only reading:
#:
#:     "that is a bad gate because thats the whole purpose of this is to run
#:     against credentials and share the wealth combine resources"
#:
#: Running against a contributor's own credential is the *product*, not a
#: degraded mode of it. Refusing to deliver what those runs produce refused the
#: thing §5.3c exists to enable: near-zero barrier to entry, pooled resources,
#: shared upside. `byo_oauth` and `byo_api_key` are therefore eligible.
#:
#: `unknown` remains ineligible, and the widening is what makes its reason
#: legible rather than incidental: a run whose provenance was never recorded
#: has no receipt chain at all. That is an objection to the *evidence*, which
#: is the axis that actually governs, so it survives a ruling that removed
#: every objection about payment.
#:
#: A frozenset rather than comparisons scattered across call sites: the set is
#: the place the rule is written down, so a ruling like this one is a single
#: edit instead of a search for every inequality that encoded the same idea --
#: which is exactly how it was applied.
DELIVERY_ELIGIBLE_CREDENTIAL_SOURCES = frozenset(
    {
        CredentialSource.OWNER_KEYS,
        CredentialSource.BYO_OAUTH,
        CredentialSource.BYO_API_KEY,
    }
)


def is_delivery_eligible(source: CredentialSource | str | None) -> bool:
    """Whether *source* is a recorded credential tier, and so may be delivered.

    Since the 2026-08-26 ruling this is a narrow question: was the credential
    provenance recorded at all? Every recorded tier is eligible; `unknown`,
    `None`, and an unrecognised string are not, because none of them names a
    run we can say anything about.

    **It is not the whole eligibility rule and never was the interesting half.**
    A passing gate, exact `GateHistory` evidence, and matching receipts are
    enforced by `services.submission_eligibility`, which is where delivery is
    actually decided. This predicate only rules out provenance we never
    captured.

    Total on purpose -- `None` and an unrecognised string are ineligible rather
    than an error. Its job is to be safe to call from a place that has not
    finished thinking, and raising there would tempt the caller into a `try`
    whose `except` says yes.
    """
    if source is None:
        return False
    try:
        return CredentialSource(source) in DELIVERY_ELIGIBLE_CREDENTIAL_SOURCES
    except ValueError:
        return False
