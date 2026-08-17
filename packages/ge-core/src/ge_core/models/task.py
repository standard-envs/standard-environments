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
    contributor_id: str  # -> User.user_id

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
    """

    task_id: UUID
    digest: Digest
    nop_reward: float | None = None  # must be 0.0
    oracle_reward: float | None = None  # must be 1.0
    canary_present: bool = False
    schema_valid: bool = False
    quality_check_passed: bool = False
    quality_check_notes: str | None = None
    checked_at: datetime | None = None

    @computed_field
    @property
    def passed(self) -> bool:
        return (
            self.nop_reward == 0.0
            and self.oracle_reward == 1.0
            and self.canary_present
            and self.schema_valid
            and self.quality_check_passed
        )
