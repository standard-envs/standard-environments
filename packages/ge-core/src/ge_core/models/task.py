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

    Three of the six values are **not a user's write** (see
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
    #: `can_edit`. Collaboration is a property of the share row, not a seventh
    #: enum value -- two places to say "may edit" is two places to disagree.
    COLLABORATIVE = "collaborative"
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


class GateRung(StrEnum):
    """The two rungs of the validity gate, in the order they must run.

    A ladder, not a pair. The rungs are not equivalent and the difference is
    the whole reason the order matters:

    * **nop is free.** A do-nothing agent writes no answer, so a well-authored
      `tests/test.sh` short-circuits to a zero reward without ever calling a
      judge. It can be run across an entire corpus for nothing.
    * **oracle costs money.** `solution/solve.sh` writes the gold answer, so the
      verifier grades for real and any task with a rubric invokes a judge.

    The gate exists to establish that a task is *in order* before a real agent
    is pointed at it (SPEC 3.4), and oracle **is** a real agent. A task where
    doing nothing already scores is measuring something other than the work, so
    running the reference solution against it answers no question -- it just
    spends money confirming a task we have already disqualified. So a failed nop
    ends the ladder, and `oracle` is only ever queued behind a clean `nop`.
    """

    NOP = "nop"
    ORACLE = "oracle"


class GateCredentialPolicy(StrEnum):
    """Which credential provenance a requested gate run may use."""

    AUTO = "auto"
    OWNER_KEYS_REQUIRED = "owner_keys_required"

    @classmethod
    def _missing_(cls, value: object) -> GateCredentialPolicy | None:
        """Accept the pre-#1581 spelling `platform_required` for one more release.

        Left out of the OpenAPI enum on purpose: new clients send `owner_keys_required`,
        and the later #1581 cleanup removes this."""
        return cls.OWNER_KEYS_REQUIRED if value == "platform_required" else None


#: What each rung must score for the task to be well-formed. A task where a
#: do-nothing agent scores above zero is rewarding something other than the
#: work; one where the reference solution scores below one has a rubric nobody
#: can satisfy.
#:
#: Here rather than beside either caller, because both the CLI's local gate and
#: the server's ladder compare against it *and* decide whether to climb on it.
#: Two copies is two thresholds, and the day one moves a task passes on a laptop
#: and fails on the server with no way to say which verdict was real -- the same
#: reasoning as `harbor.scoring.main_score`. `GateRung` is a `StrEnum` and hashes
#: as its value, so a caller holding Harbor's bare agent name can index this
#: without converting.
RUNG_TARGETS: dict[GateRung, float] = {GateRung.NOP: 0.0, GateRung.ORACLE: 1.0}


class GateError(StrEnum):
    """Why the validity gate produced no trial result at all.

    A taxonomy rather than free text because "how many tasks voided, and on
    what" is a question the authoring loop has to answer continuously (SPEC
    8.4b-i layer 2, 8.4d harness attribution). Free text answers it with a
    `LIKE '%image%'` that is wrong the first time someone rewords a message,
    and a void that cannot be counted cannot be excluded from metrics -- which
    is exactly what SPEC 8.4d requires of a harness-attributable failure.

    Every member below is a failure mode the spec already observed or named;
    none is invented. The catch-all exists so an unrecognised failure is
    recorded honestly rather than forced into the nearest wrong bucket, and
    `gate_error_detail` carries the message the code cannot.
    """

    #: Harbor's `RewardFileNotFoundError`: the trial ran and wrote no reward
    #: file. The canonical void, verified in the spike (SPEC 5.3a).
    REWARD_FILE_MISSING = "reward_file_missing"
    #: The agent or verifier image could not be resolved or pulled (SPEC 8.4b).
    IMAGE_UNRESOLVABLE = "image_unresolvable"
    #: The verifier itself crashed rather than scoring low (SPEC 8.4b).
    VERIFIER_FAILED = "verifier_failed"
    #: An expected artifact handoff between agent and verifier was absent
    #: (SPEC 8.4b, the `environment_mode = "separate"` path).
    ARTIFACT_MISSING = "artifact_missing"
    #: A judge API error -- auth, rate limit, overload -- voided the whole
    #: trial, taking the programmatic dimensions with it (SPEC 5.3a).
    JUDGE_UNAVAILABLE = "judge_unavailable"
    #: The trial exceeded its wall clock (SPEC 8.4d, harness-attributable).
    TIMEOUT = "timeout"
    #: The container died mid-trial (SPEC 8.4d, harness-attributable).
    CONTAINER_CRASHED = "container_crashed"
    #: Credentials failed at run time (SPEC 8.4d, harness-attributable).
    CREDENTIALS_FAILED = "credentials_failed"
    #: Anything else the runner could not classify. Deliberately last: a code
    #: that means "unclassified" is honest, and forcing an unknown failure into
    #: a specific bucket makes the taxonomy lie.
    HARNESS_ERROR = "harness_error"


class GateOutcome(StrEnum):
    """What a recorded gate row *means*, named once for every caller.

    SPEC 8.4b gives four meanings and R9 insists they stay distinct; a fifth,
    `NOT_RUN`, is the state every row is in before the gate has ever executed,
    and a sixth, `CHECKS_FAILED`, is the remainder (see `gate_outcome`).

    The API, the CLI, and the web client all need this vocabulary. Deriving it
    three times is how three surfaces end up disagreeing about whether a void
    trial is a zero -- which is the confusion this whole ticket exists to end.
    """

    #: Positive evidence that the gate could not answer: an exception count
    #: above zero, or a harness-level failure that produced no trial at all.
    VOID = "void"
    #: The gate has never executed against this bundle.
    NOT_RUN = "not_run"
    #: A do-nothing agent scored above zero -- the task measures nothing.
    NOP_POSITIVE = "nop_positive"
    #: The reference solution does not satisfy the criteria.
    ORACLE_BELOW_ONE = "oracle_below_one"
    #: Both rungs are clean but one of canary / schema / quality is not.
    CHECKS_FAILED = "checks_failed"
    #: All five checks hold and nothing voided. Mirrors `passed` exactly.
    PASSING = "passing"


#: The order `gate_outcome` tests its branches. The ordering *is* the product
#: decision, so it is written down once here rather than implied by the shape of
#: an if-chain.
#:
#: `VOID` outranks everything, including `NOT_RUN`. A recorded exception is
#: positive evidence that a trial happened and produced nothing; a NULL
#: `checked_at` is only the absence of evidence, and absence must not outrank
#: presence. It also outranks the two reward outcomes because a void trial wrote
#: no reward file, so any reward value sitting beside it is stale or meaningless
#: and must never be the headline (SPEC 5.3a, R9).
GATE_OUTCOME_PRECEDENCE: tuple[GateOutcome, ...] = (
    GateOutcome.VOID,
    GateOutcome.NOT_RUN,
    GateOutcome.NOP_POSITIVE,
    GateOutcome.ORACLE_BELOW_ONE,
    GateOutcome.CHECKS_FAILED,
    GateOutcome.PASSING,
)


def gate_exceptions_clear(
    nop_exceptions: int | None, oracle_exceptions: int | None
) -> bool:
    """Whether neither rung recorded an exception.

    `None` counts as zero, mirroring the database's
    `COALESCE(nop_exceptions, 0) = 0` exactly. NULL means "the runner has not
    said", and a gate that has not run fails on `nop_reward` already -- making
    it fail twice would not make it more failed, and the two spellings must
    agree or `passed` means one thing in Postgres and another in Python.
    """
    return (nop_exceptions or 0) == 0 and (oracle_exceptions or 0) == 0


def gate_passed(
    *,
    nop_reward: float | None,
    oracle_reward: float | None,
    nop_exceptions: int | None,
    oracle_exceptions: int | None,
    gate_error: GateError | None,
    canary_present: bool,
    schema_valid: bool,
    quality_check_passed: bool,
) -> bool:
    """The five checks, plus the two conditions that make an answer possible.

    Conjunct-for-conjunct the generated `passed` column on
    `validity_gate_results`. A divergence here means the answer depends on who
    is asked, and `alembic check` cannot catch it -- it warns "Computed default
    ... cannot be modified" and moves on. `test_generated_passed_matches_ge_core`
    is what actually holds the two together.
    """
    return (
        gate_error is None
        and gate_exceptions_clear(nop_exceptions, oracle_exceptions)
        and nop_reward == 0.0
        and oracle_reward == 1.0
        # canary is provenance, not a check (ruling 2026-08-27) -- counting
        # it made PASSING unreachable for the whole imported corpus.
        and schema_valid
        and quality_check_passed
    )


def gate_outcome(
    *,
    checked_at: datetime | None,
    nop_reward: float | None,
    oracle_reward: float | None,
    nop_exceptions: int | None,
    oracle_exceptions: int | None,
    gate_error: GateError | None,
    canary_present: bool,
    schema_valid: bool,
    quality_check_passed: bool,
) -> GateOutcome:
    """Map a stored gate row to its SPEC 8.4b meaning.

    One function, so the API, the CLI, and the web client cannot each invent a
    slightly different reading of the same row. Precedence is
    `GATE_OUTCOME_PRECEDENCE` and the reasoning lives there.

    `PASSING` mirrors `gate_passed` rather than a friendlier four-check
    variant. `quality_check_passed` is false on every row today, so `PASSING` is
    currently unreachable -- that is a real gap in the pipeline, not something
    to paper over by giving the read model a lower bar than the database.
    """
    if gate_error is not None or not gate_exceptions_clear(
        nop_exceptions, oracle_exceptions
    ):
        return GateOutcome.VOID
    if checked_at is None:
        return GateOutcome.NOT_RUN
    if nop_reward != 0.0:
        return GateOutcome.NOP_POSITIVE
    if oracle_reward != 1.0:
        return GateOutcome.ORACLE_BELOW_ONE
    # canary excluded from checks per the same ruling as gate_passed.
    if not (schema_valid and quality_check_passed):
        return GateOutcome.CHECKS_FAILED
    return GateOutcome.PASSING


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
