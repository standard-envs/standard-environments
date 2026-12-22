"""Task QA public requests and the fenced container broker protocol."""

from __future__ import annotations

import re
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ge_core.conversation_tools import DEFAULT_PLUGIN

MAX_SELECTED_RUNS = 100
# Review (PR 1446, byte bound): a selection has no job, trial or byte cap; none
# had a measured reason, and stored contexts peaked at 152 KB on 2026-11-03.
# Packet byte limits still bound what a turn reads.
#: The conversation title column's limit.
QA_TITLE_CHARS = 160


class QaModel(BaseModel):
    """Strict inputs prevent silent widening of an evidence or edit request."""

    model_config = ConfigDict(extra="forbid")


class QaEvidenceExecution(QaModel):
    """A retained execution and the configuration used to filter its evidence."""

    run_id: UUID
    created_at: str
    job_id: UUID
    task_id: UUID
    task_name: str
    task_org: str
    task_version: int
    task_digest: str
    trial_id: UUID | None
    model: str
    model_key: str | None = None
    model_name: str | None = None
    model_provider: str | None = None
    reasoning_effort: str | None = None
    harness: str
    version: str
    status: str


class QaEvidencePart(QaModel):
    """One saved model group within the Model groups choice."""

    id: str
    name: str
    choices: list[int]


class QaEvidenceGroup(QaModel):
    """A saved comparison and indices into the shared execution inventory."""

    id: str
    name: str
    unavailable: bool
    choices: list[int]
    #: Model groups lists each saved group here; Standard groups have none.
    parts: list[QaEvidencePart] | None = None


class QaEvidenceChoices(QaModel):
    """Typed comparison choices for the private benchmark evidence picker."""

    max_selected_runs: int = MAX_SELECTED_RUNS
    groups: list[QaEvidenceGroup]
    executions: list[QaEvidenceExecution]


class QaEvidenceFilter(QaModel):
    """Frozen display choices; absent arrays mean all and empty arrays mean none."""

    comparison_id: str
    model: str = ""
    model_keys: list[str] | None = None
    task_ids: list[UUID] | None = None
    harness: str = ""
    version: str = ""
    run_id: str = ""


class QaEvidencePartMeta(QaModel):
    """One saved model group entry inside the Model groups catalog choice."""

    id: str
    name: str


class QaEvidenceGroupMeta(QaModel):
    """Metadata for one selectable comparison group, without execution inventory."""

    id: str
    name: str
    unavailable: bool
    #: Saved model groups when `id == "models"`; None for Standard, Legacy and All.
    parts: list[QaEvidencePartMeta] | None = None


class QaEvidenceGroups(QaModel):
    """Stage 1 group catalog for owner/admin benchmark Task QA evidence selection."""

    max_selected_runs: int = MAX_SELECTED_RUNS
    groups: list[QaEvidenceGroupMeta]


class QaEvidenceSelectionRequest(QaModel):
    """Stage 2 read-only preview request for one comparison group and filter."""

    filter: QaEvidenceFilter
    include_selection: bool = True
    #: Offset into lossless 50-run pages of matching runs; never drops matches.
    run_offset: int = Field(default=0, ge=0)


class QaEvidenceModelChoice(QaModel):
    """One distinct model identity observed in the selected comparison group."""

    key: str
    model: str
    model_name: str | None = None
    model_provider: str | None = None
    reasoning_effort: str | None = None


class QaEvidenceTaskChoice(QaModel):
    """One distinct task observed in the selected comparison group."""

    task_id: UUID
    task_org: str
    task_name: str
    task_version: int


class QaEvidenceRunChoice(QaModel):
    """One matching run in newest-first order with its 1-based display index."""

    run_id: UUID
    created_at: str
    index: int


class QaEvidenceFrozenSelection(QaModel):
    """Exact frozen run, job, trial and task identities within run capacity."""

    group_ids: list[UUID]
    selected_jobs: dict[UUID, list[UUID]]
    trial_ids: list[UUID]
    task_ids: list[UUID]


class QaEvidenceSelection(QaModel):
    """Stage 2 scoped facets, counts, digest and bounded selection for one group."""

    max_selected_runs: int = MAX_SELECTED_RUNS
    unavailable: bool
    #: Only the run choices fit. Counts, filters and selected identities still apply.
    runs_only: bool = False
    #: Distinct models for Standard/Legacy/All; empty when `parts` lists Model groups.
    models: list[QaEvidenceModelChoice]
    parts: list[QaEvidencePartMeta] | None = None
    tasks: list[QaEvidenceTaskChoice]
    harnesses: list[str]
    versions: list[str]
    #: Lossless 50-run page slice starting at `run_offset`.
    runs: list[QaEvidenceRunChoice]
    #: Populated when `filter.run_id` matches outside the current 50-run page slice.
    selected_run: QaEvidenceRunChoice | None = None
    runs_total: int
    runs_next_offset: int | None = None
    run_count: int
    task_count: int
    job_count: int
    trial_count: int
    oversized: bool
    selection_digest: str | None = None
    selection: QaEvidenceFrozenSelection | None = None


class QaAnalyzeSelection(QaModel):
    """Analyze selectors are resolved against canonical graded leaderboard evidence."""

    grouping: Literal["standard", "models"] = "standard"
    #: The saved Standard group; Model groups has one setup per benchmark and no group.
    group_id: UUID | None = None
    partition_id: str | None = Field(default=None, max_length=160)
    revision: str = Field(
        max_length=160,
        description="Frozen handoff revision; retained chats do not track live groups.",
    )
    candidate_ids: list[str] = Field(min_length=1, max_length=100)
    evidence_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    analysis_ids: list[UUID] = Field(default_factory=list, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def drop_legacy_baseline(cls, value: Any) -> Any:
        """Chats frozen while the baseline existed keep that key, which is ignored."""
        if isinstance(value, dict) and "baseline_id" in value:
            return {k: v for k, v in value.items() if k != "baseline_id"}
        return value

    @model_validator(mode="after")
    def standard_names_its_group(self) -> QaAnalyzeSelection:
        """A Standard selection resolves one saved group."""
        if self.grouping == "standard" and self.group_id is None:
            raise ValueError("group_id is required for the standard grouping")
        return self


class QaContext(QaModel):
    """The sources explicitly selected by the user, frozen on every turn."""

    task_ids: list[UUID] = Field(default_factory=list)
    group_ids: list[UUID] = Field(default_factory=list)
    job_ids: list[UUID] = Field(default_factory=list)
    analysis_ids: list[UUID] = Field(default_factory=list)
    #: A collection's picked files; repository sessions take the Prompts ticks instead.
    editable_paths: list[str] = Field(default_factory=list)

    selected_jobs: dict[UUID, list[UUID]] | None = None
    trial_ids: list[UUID] | None = None
    evidence_filter: QaEvidenceFilter | None = None
    analyze_selection: QaAnalyzeSelection | None = None
    #: The issue this conversation sets out to fix; its refinements carry it onward.
    issue_id: UUID | None = None

    @model_validator(mode="after")
    def unique(self) -> QaContext:
        """Deduplicate sources without changing their display order."""
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, list):
                setattr(self, name, list(dict.fromkeys(value)))
        return self


class QaIssueStart(QaModel):
    """A conversation's start from one issue: its evidence and what to ask for."""

    context: QaContext
    title: str
    objective: str


class QaCreate(QaModel):
    """Start a private conversation in a benchmark or selected My Tasks."""

    plugin: str = Field(default=DEFAULT_PLUGIN, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    benchmark_id: UUID | None = None
    title: str | None = Field(default=None, min_length=1, max_length=QA_TITLE_CHARS)
    context: QaContext = Field(default_factory=QaContext)


class QaMessage(QaModel):
    """A retry-safe message naming the evidence selection the user saw."""

    request_id: UUID
    message: str = Field(min_length=1, max_length=64000)
    intent: Literal["question", "refine"] = "question"
    context_revision: int = Field(ge=1)


class QaContextUpdate(QaModel):
    """Compare-and-swap context changes cannot silently race another tab."""

    expected_revision: int = Field(ge=1)
    context: QaContext


class QaFeedback(QaModel):
    """Explicit feedback retained with an exportable conversation turn."""

    value: Literal["positive", "negative"] | None


_SHA256_DIGEST_PATTERN = r"^sha256:[a-f0-9]{64}$"
_CHECKPOINT_DIGEST_RE = re.compile(_SHA256_DIGEST_PATTERN)


class QaChange(QaModel):
    """Proposed prompt bytes and the digest of the version they replace."""

    path: str = Field(min_length=1, max_length=1024)
    base_digest: str = Field(pattern=_SHA256_DIGEST_PATTERN)
    content: str = Field(max_length=2 * 1024 * 1024)


class QaPropose(QaModel):
    """An isolated candidate; preparing it never writes to the prompt workspace."""

    request_id: UUID
    rationale: str = Field(min_length=1, max_length=16000)
    changes: list[QaChange] = Field(min_length=1, max_length=200)


def _is_checkpoint_artifact(item: object) -> bool:
    """True when *item* has the trace fields conversation and Zero read."""
    if not isinstance(item, dict):
        return False
    path, digest = item.get("path"), item.get("digest")
    fmt, size = item.get("format"), item.get("size_bytes")
    atif = item.get("atif_status")
    return (
        isinstance(path, str)
        and bool(path)
        and isinstance(digest, str)
        and bool(_CHECKPOINT_DIGEST_RE.fullmatch(digest))
        and isinstance(fmt, str)
        and bool(fmt)
        and isinstance(size, int)
        and not isinstance(size, bool)
        and size >= 0
        and (atif is None or isinstance(atif, str))
    )


class QaRuntimeEvent(QaModel):
    """A deduplicated event from the current container generation."""

    event_id: UUID
    turn_id: UUID | None = None
    kind: Literal[
        "text",
        "activity",
        "completed",
        "failed",
        "interrupted",
        "checkpoint",
        "idle",
        "usage",
    ]
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def checkpoint_artifacts_are_an_array(self) -> QaRuntimeEvent:
        """Refuse malformed checkpoint artifact lists or incomplete descriptors."""
        if self.kind != "checkpoint" or "artifacts" not in self.payload:
            return self
        artifacts = self.payload["artifacts"]
        if not isinstance(artifacts, list):
            raise ValueError("checkpoint artifacts must be an array")
        if not all(_is_checkpoint_artifact(item) for item in artifacts):
            raise ValueError(
                "checkpoint artifact descriptors require non-empty path, sha256 digest,"
                " format, and non-negative integer size_bytes"
            )
        return self


class QaToolCall(QaModel):
    """Tools execute only in the currently running turn's evidence scope."""

    turn_id: UUID
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
