"""API reads and writes for a repository benchmark's prompt workspace."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from ge_cli_core.repo_manifest import MAX_PROMPT_PATHS


class PromptFileRead(BaseModel):
    """One prompt file of the repository, marked when the workspace edited it."""

    path: str
    size: int
    #: The workspace holds its own content for this path.
    edited: bool = False
    #: Edited from a blob the imported commit no longer has.
    changed_upstream: bool = False
    #: An exact retained instruction edit can use the instruction recovery routes.
    instruction_recovery: bool = False
    #: The edit's content digest, so a client can tell one edit from the next.
    digest: str | None = None


class PromptSkillRead(BaseModel):
    """One skill folder under a declared skills root, with its files."""

    folder: str
    path: str
    files: list[PromptFileRead]


class PromptTaskRead(BaseModel):
    """One imported task and where its instruction lives in the repository."""

    task_id: UUID
    name: str
    folder: str
    path: str
    #: Executable root and single-step instruction files in the imported bundle.
    instruction_paths: list[str] = Field(default_factory=list)
    edited: bool = False
    #: Whether this revision changes an executable instruction declared by the task.
    instruction_edited: bool = False
    draft_id: UUID | None = None
    #: The draft's current revision, which a launch names to run it.
    revision_id: UUID | None = None
    #: Paths besides the instruction where the draft differs from its task.
    other_changes: list[str] = Field(default_factory=list)


class PromptPullRequestLink(BaseModel):
    """The pull request a workspace opened on its repository."""

    number: int
    url: str
    branch: str


class PromptViewWrite(BaseModel):
    """The caller's ticks on a benchmark's prompts, saved whole on every change."""

    # Unbounded on purpose: the row is the caller's own view state, read back only by
    # them, and this repo adds no cap without a recorded incident or measurement. Paths
    # are not trusted: a remembered path opens only if the fresh listing still has it.
    #: Files open to edit, in the order they were opened.
    open_paths: list[str] = Field(default_factory=list)
    #: Tasks ticked for a bulk instruction edit.
    selected_task_ids: list[UUID] = Field(default_factory=list)


class PromptViewRead(PromptViewWrite):
    """The caller's remembered ticks; `saved` is false until they first tick one."""

    saved: bool = False


class PromptRecoveryPrecondition(BaseModel):
    """Expected retained draft identity, supplied only for recovery operations."""

    draft_id: UUID
    revision_id: UUID


class PromptInstructionRecoveryRead(PromptFileRead):
    """A retained instruction and its exact old draft identity."""

    folder: str
    task_id: UUID
    draft_id: UUID
    revision_id: UUID


class PromptRebaseConflictRead(BaseModel):
    """Legacy edits that must be reviewed before the workspace changes imports."""

    message: str
    import_id: UUID | None
    instructions: list[PromptInstructionRecoveryRead]


class PromptListingRead(BaseModel):
    """What a benchmark's repository declares as prompts at the imported commit."""

    #: The owner picked these prompts; otherwise they come from `se.toml`.
    picked: bool = False
    #: The pull request the workspace opened, as last pushed.
    pull_request: PromptPullRequestLink | None = None
    benchmark_id: UUID
    source_id: UUID
    full_name: str
    commit: str
    skills: list[PromptSkillRead]
    files: list[PromptFileRead]
    tasks: list[PromptTaskRead]
    #: The skills roots and file paths or globs this listing applied (picks or
    #: `se.toml`), unexpanded, so the picker re-saves what was configured.
    roots: PromptPicks = Field(default_factory=lambda: PromptPicks())
    #: Edits of files the listing no longer shows (gone from the commit or no longer
    #: picked); they still reach a pull request until discarded.
    unlisted: list[PromptFileRead] = []
    #: The caller's own ticks from their last visit, wherever it was.
    view: PromptViewRead = Field(default_factory=lambda: PromptViewRead())
    rebase_conflict: PromptRebaseConflictRead | None = None


class PromptEditRead(BaseModel):
    """A saved edit: the path, and for an instruction the draft that holds it."""

    path: str
    edited: bool
    size: int
    draft_id: UUID | None = None
    revision_id: UUID | None = None


class ReplaceInstructions(BaseModel):
    """Replace every occurrence of `old` with `new` in each selected instruction."""

    op: Literal["replace"]
    # Review finding (STA-338, bound this bulk edit or its 422) shown invalid:
    # the serial loop and the nonmember join predate this change. STA-338
    # removes an undated cap under Code rule 12. A pre-parse budget, a shorter
    # 422, or a resumable job needs a dated incident.
    task_ids: list[UUID] = Field(min_length=1)
    old: Annotated[str, Field(min_length=1, max_length=100_000)]
    new: Annotated[str, Field(max_length=100_000)]


class AppendInstructions(BaseModel):
    """Add `text` as a closing paragraph of each selected instruction."""

    op: Literal["append"]
    task_ids: list[UUID] = Field(min_length=1)
    text: Annotated[str, Field(min_length=1, max_length=100_000)]


type InstructionsEdit = Annotated[
    ReplaceInstructions | AppendInstructions, Field(discriminator="op")
]


class InstructionOutcome(BaseModel):
    """What a bulk edit did to one task."""

    task_id: UUID
    path: str
    edited: bool
    #: Why the instruction was left as it was, when it was.
    reason: str | None = None
    draft_id: UUID | None = None


class InstructionsEditRead(BaseModel):
    """The tasks a bulk edit changed and the ones it left alone."""

    items: list[InstructionOutcome]


class PromptOverlaysRead(BaseModel):
    """The skill overlays a comparison runs; both None when no skills are declared."""

    committed_overlay_id: UUID | None = None
    edited_overlay_id: UUID | None = None
    #: The issue the skill edits came from, sent back with the comparison's launch.
    origin_issue_id: UUID | None = None


class PromptTreeEntry(BaseModel):
    """One folder or file of the repository at the imported commit."""

    path: str
    kind: Literal["folder", "file"]
    size: int = 0


class PromptTreeRead(BaseModel):
    """The repository's folders and files at the commit, to pick prompts from."""

    commit: str
    entries: list[PromptTreeEntry]


class PromptPicks(BaseModel):
    """The prompts a benchmark edits: skill folders (or folders of them) and files."""

    skills: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=MAX_PROMPT_PATHS
    )
    files: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=MAX_PROMPT_PATHS
    )


class PromptPullRequestStart(BaseModel):
    """Where to send the owner to sign in to GitHub for the pull request."""

    authorize_url: str


class PromptPullRequestPush(BaseModel):
    """GitHub's sign-in code and the state the start handed out."""

    code: str = Field(min_length=1, max_length=512)
    state: str = Field(min_length=1, max_length=512)


class PromptPullRequestRead(PromptPullRequestLink):
    """The pushed commit and the repository paths it wrote."""

    commit: str
    files: list[str]
