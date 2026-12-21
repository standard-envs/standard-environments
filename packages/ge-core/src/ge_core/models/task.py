"""Task index -- SPEC 7.1 category C.

The bundle itself is never in Postgres. It is a content-addressed blob in
object storage and this is the row that points at it: one row per *version*,
identified by digest. Editing a task writes a new digest and a new row; nothing
mutates in place, which is where SCD-2 versioning across ~65 tables went (SPEC
2, 1.6).

Everything here besides the digest is promoted metadata -- the fields we filter,
sort, and search on. The rule for adding one: it must appear in a WHERE or
ORDER BY. Anything a human merely reads comes from the bundle, because a column
that only feeds a detail page is a column that will disagree with the bundle
eventually, and the bundle is the truth.

Task state is `ReviewState` rather than a second enum. A task's lifecycle *is*
the review pipeline (SPEC 7); two enums over one lifecycle drift.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field, computed_field

from ge_cli_core.gate import GATE_OUTCOME_PRECEDENCE as GATE_OUTCOME_PRECEDENCE
from ge_cli_core.gate import RUNG_TARGETS as RUNG_TARGETS
from ge_cli_core.gate import GateCredentialPolicy as GateCredentialPolicy
from ge_cli_core.gate import GateError as GateError
from ge_cli_core.gate import GateOutcome as GateOutcome
from ge_cli_core.gate import GateRung as GateRung
from ge_cli_core.gate import gate_exceptions_clear as gate_exceptions_clear
from ge_cli_core.gate import gate_outcome as gate_outcome
from ge_cli_core.gate import gate_passed as gate_passed
from ge_core.models.common import Digest
from ge_core.models.review import ReviewState


class TaskVisibility(StrEnum):
    """Who may see a task version -- D17's ladder, as one ordered enum.

    **Private by default** (R1). Nothing a contributor authors is visible to
    another contributor until they choose it, which is the opposite of the rule
    this replaces: visibility used to be derived from `ReviewState`, so
    "reviewed" and "visible" were the same fact and an accepted task was
    world-readable whether or not its author wanted that.

    The two axes now AND rather than substitute (R1). `state` says how far
    through review a task is; `visibility` says who the author opened it to.
    Neither implies the other, and the one place they still meet is `LISTED` --
    a marketplace listing is a review outcome, so it additionally requires
    `state = accepted`.

    Three of the values are **not a user's write** (see
    `NOT_USER_SETTABLE`). They are outcomes of something else happening --
    curation, review, an RFQ submission -- and a route that let a contributor
    type them would let anyone publish to the catalog by PATCH.

    `BENCHMARK` is the one value that is deliberately public regardless of
    state (R25): the imported corpus is meant to be opened, read, and forked as
    a teaching surface (SPEC 8.4a, 8.5), and it never passes through the
    contributor review pipeline that would otherwise mark it accepted.
    """

    #: Author only. The default for everything anyone writes.
    PRIVATE = "private"
    #: Readable by the users named in `task_shares`.
    SHARED = "shared"
    #: Readable *and* writable by the users named in `task_shares` who hold
    #: `can_edit`. Collaboration is a property of the share row, not a separate
    #: enum value -- two places to say "may edit" is two places to disagree.
    COLLABORATIVE = "collaborative"
    #: The author opened this fork version to signed-in readers.
    PUBLIC_FORK = "public_fork"
    #: Disclosed to the lab whose RFQ it answers. Written by the RFQ submission
    #: service, never by a user (`rfq_submissions` is the relational record of
    #: the same event).
    RFQ_SUBMITTED = "rfq_submitted"
    #: Imported reference corpus, public and clonable (R25, SPEC 8.5).
    BENCHMARK = "benchmark"
    #: Published to the catalog. A review outcome, and additionally gated on
    #: `provenance.is_sellable` by `LISTING_PROVENANCE_TRIGGER`.
    LISTED = "listed"

    @property
    def is_public(self) -> bool:
        """Whether this value alone makes a task readable by any principal.

        A property rather than a comparison at each call site, for the same
        reason as `TaskProvenance.is_sellable`: "which values are public" is
        one rule, and spelling it out in the predicate, the router, and the CLI
        is how two of the three end up disagreeing.
        """
        return self in (TaskVisibility.BENCHMARK, TaskVisibility.LISTED)


#: The values no route may accept from a caller.
#:
#: Each is a record that something *else* happened: `BENCHMARK` that the corpus
#: was curated, `LISTED` that a review accepted the task, `RFQ_SUBMITTED` that a
#: submission row exists. Letting a user set them directly would make the
#: record forgeable, so the database refuses the write
#: (`TASK_VISIBILITY_TRIGGER`) and the API refuses it earlier for a readable
#: error. Two layers, because the trigger is the guarantee and the 422 is the
#: user experience.
NOT_USER_SETTABLE: frozenset[TaskVisibility] = frozenset(
    {
        TaskVisibility.RFQ_SUBMITTED,
        TaskVisibility.BENCHMARK,
        TaskVisibility.LISTED,
    }
)

#: The values whose audience is `task_shares` rather than everyone or nobody.
SHARE_SCOPED: frozenset[TaskVisibility] = frozenset(
    {
        TaskVisibility.SHARED,
        TaskVisibility.COLLABORATIVE,
        TaskVisibility.RFQ_SUBMITTED,
    }
)


def default_visibility_for_new_tasks() -> TaskVisibility:
    """**The private-by-default switch. This is the only place it lives.**

    Every task created through the ORM gets its initial visibility from here --
    it is wired as the Python-side `default` on `Task.visibility`, so no ingest
    path, importer, or future authoring route has to know the rule or remember
    to apply it. Changing what a new task gets means changing this function or
    the setting it reads, and nothing else. Not a literal repeated per call
    site, and not a column default that would need a migration to move.

    **Today it returns `BENCHMARK`, which is public.** Private-by-default is
    meaningless before user identity exists: with a dev-header provider there
    is one principal and no owner to be private *from*, and everything in the
    system right now is the imported benchmark corpus, which is public by
    provenance anyway (R25).

    **When real auth lands it returns `PRIVATE`, automatically.** The condition
    is `identity.backend`, already in config as `dev_header | oidc` -- the same
    switch that turns on real user ids turns on private-by-default, because
    they are the same event (R1: private means an individual user's own tasks).
    P4 does not have to find this function; flipping the identity backend is
    enough. `identity.default_task_visibility` overrides both directions for an
    operator who wants the post-auth behaviour early.

    What this does *not* govern: `provenance = benchmark_reference` rows are
    forced public by `TASK_VISIBILITY_TRIGGER` regardless of this setting, and
    forks are forced private by the same trigger. Those are properties of the
    row, not defaults, so they belong to the database rather than here.
    """
    # Imported at call time, not at module scope: `ge_core.config` must stay
    # free of any dependency on the models, or the two form an import cycle.
    from ge_core.config import IdentityBackend, get_settings

    identity = get_settings().identity
    if identity.default_task_visibility is not None:
        return TaskVisibility(identity.default_task_visibility)
    if identity.backend is IdentityBackend.DEV_HEADER:
        return TaskVisibility.BENCHMARK
    return TaskVisibility.PRIVATE


class TaskProvenance(StrEnum):
    """Where a task version came from, and therefore what may be done with it.

    This is a *commercial* boundary, not a lifecycle one -- which is why it is
    separate from `ReviewState`. A task can be fully accepted and still be
    ineligible for sale.

    `BENCHMARK_REFERENCE` is the case SPEC 8.6 creates: the converted
    apex-agents corpus is the first benchmark suite and the seed content for
    the task explorer. It is ours to run and to publish leaderboards from, and
    it is *not* contributor-owned inventory. Letting it appear in a catalog
    listing or an RFQ delivery would mean selling work we did not commission and
    paying nobody for it, and it would also leak benchmark content to the labs
    being benchmarked.

    Default is `CONTRIBUTED` so every existing row and every ordinary submission
    keeps its current meaning; promotion out of `BENCHMARK_REFERENCE` is an
    explicit, deliberate write.
    """

    #: Authored by a contributor through the normal pipeline. Sellable.
    CONTRIBUTED = "contributed"
    #: Imported reference/benchmark corpus (SPEC 8.6). Never sellable, never
    #: catalog-listed, until explicitly promoted.
    BENCHMARK_REFERENCE = "benchmark_reference"

    @property
    def is_sellable(self) -> bool:
        """Whether a listing may reference a task of this provenance.

        A property rather than a comparison at each call site: "which
        provenances may be sold" is one rule, and spelling it out in five
        routers is how four of them end up disagreeing.
        """
        return self is TaskProvenance.CONTRIBUTED

    @property
    def imported_state(self) -> ReviewState:
        """The review state an import writes; the admin import replaces task review."""
        return _IMPORTED_STATE[self]


#: Principal ruling (2026-09-28): benchmark imports have no per-task review.
_IMPORTED_STATE: dict[TaskProvenance, ReviewState] = {
    TaskProvenance.CONTRIBUTED: ReviewState.DRAFT,
    TaskProvenance.BENCHMARK_REFERENCE: ReviewState.ACCEPTED,
}


class TaskRecord(BaseModel):
    """One immutable version of one task.

    `org` and `name` are Harbor's `PackageTaskId` shape, and `digest` is
    Harbor's `DatasetTaskRef.digest` -- so a row here converts to a Harbor task
    reference without translation, which is the whole point of D11.
    """

    task_id: UUID
    org: str
    name: str
    version: int = Field(ge=1)  # monotonic per (org, name); digest is the identity
    digest: Digest  # -> the bundle in object storage
    state: ReviewState = ReviewState.DRAFT
    #: Commercial eligibility, orthogonal to `state` (SPEC 8.6). See
    #: `TaskProvenance` for why the two are not one field.
    provenance: TaskProvenance = TaskProvenance.CONTRIBUTED
    #: Who may see this version (D17, R1). A third orthogonal axis, defaulted
    #: to the narrowest value: a task nobody chose to share is a task nobody
    #: else can read, whatever its review state.
    visibility: TaskVisibility = TaskVisibility.PRIVATE
    contributor_id: str  # -> User.user_id
    #: The digest of the version this one was forked from (SPEC 8.4g). A
    #: *digest*, not a task id, because diagnostics join on digests and a fork
    #: must never be confusable with the parent version it came from. Null for
    #: everything authored from scratch.
    forked_from_digest: Digest | None = None

    # --- promoted search metadata (queried, not merely displayed) ---
    title: str
    summary: str | None = None
    domain: str  # free-form by design: the catalog's domains are product data
    difficulty: str | None = None  # matches Harbor's Difficulty vocabulary
    tags: frozenset[str] = Field(default_factory=frozenset)
    #: `[ge] profile_version` from task.toml. Null means plain Harbor, which is
    #: legal -- our profile is additive and stock bundles must stay runnable
    #: (SPEC 3.1).
    profile_version: str | None = None
    #: The `version` declared inside task.toml -- a *format* schema version, not
    #: a release. Tracked separately because a format bump is a migration event
    #: for this index (SPEC, version note).
    task_format_version: str | None = None
    has_structured_prompt: bool = False  # prompt/messages.json present (SPEC 3.2)
    has_golden_trajectory: bool = False  # solution/trajectory.jsonl present
    app_slugs: frozenset[str] = Field(default_factory=frozenset)  # catalog apps used

    created_at: datetime | None = None
    superseded_by_task_id: UUID | None = None

    @computed_field
    @property
    def qualified_name(self) -> str:
        """Harbor's `org/name` form."""
        return f"{self.org}/{self.name}"


class ValidityGateResult(BaseModel):
    """The SPEC 3.4 gate, recorded.

    Stored rather than recomputed because it is the evidence behind the
    `validated` state and because re-running it costs a metered trial. Each
    field is one of the five checks, and all five must pass -- a partial pass is
    a failure, not a warning.

    The nop/oracle pair is the load-bearing one: a task where a do-nothing agent
    scores above zero measures nothing, and one where the oracle scores below
    one cannot be solved. rl-studio had no equivalent check at all (SPEC 1.5).

    The exception counts are the third meaning that pair cannot carry on its
    own. A trial that threw produced *no reward file*, so it is void, not
    failed (SPEC 5.3a, R9) -- and once a number is written to `nop_reward`,
    "scored 0.0" and "voided" are indistinguishable forever. `outcome` is where
    that distinction is spelled out for callers.
    """

    task_id: UUID
    digest: Digest
    nop_reward: float | None = None  # must be 0.0
    oracle_reward: float | None = None  # must be 1.0
    #: Exceptions Harbor reported on each rung. NULL means the runner has not
    #: said; 0 means it ran and threw nothing. Those are different facts, and
    #: `_write_gate` writes NULL on purpose (SPEC 5.3a "Exceptions 0").
    nop_exceptions: int | None = Field(default=None, ge=0)
    oracle_exceptions: int | None = Field(default=None, ge=0)
    #: A harness-level failure that produced no trial at all, as a queryable
    #: code. NULL means the harness did not fail -- never "we do not know".
    gate_error: GateError | None = None
    #: The message behind `gate_error`, for a human reading one row. Never
    #: filtered on; the code is what queries use.
    gate_error_detail: str | None = None
    canary_present: bool = False
    schema_valid: bool = False
    quality_check_passed: bool = False
    quality_check_notes: str | None = None
    checked_at: datetime | None = None

    @computed_field
    @property
    def passed(self) -> bool:
        return gate_passed(
            nop_reward=self.nop_reward,
            oracle_reward=self.oracle_reward,
            nop_exceptions=self.nop_exceptions,
            oracle_exceptions=self.oracle_exceptions,
            gate_error=self.gate_error,
            canary_present=self.canary_present,
            schema_valid=self.schema_valid,
            quality_check_passed=self.quality_check_passed,
        )

    @computed_field
    @property
    def outcome(self) -> GateOutcome:
        return gate_outcome(
            checked_at=self.checked_at,
            nop_reward=self.nop_reward,
            oracle_reward=self.oracle_reward,
            nop_exceptions=self.nop_exceptions,
            oracle_exceptions=self.oracle_exceptions,
            gate_error=self.gate_error,
            canary_present=self.canary_present,
            schema_valid=self.schema_valid,
            quality_check_passed=self.quality_check_passed,
        )
