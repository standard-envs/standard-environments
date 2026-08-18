"""App catalog and component registry -- SPEC 7.1 category B.

An `AppDefinition` is the manifest for one curated application: the software
itself, the MCP server exposing it, its seed data, and what it needs to run
(SPEC 5.3). Selecting apps in the workbench writes `[[environment.mcp_servers]]`
entries and Dockerfile install lines from these fields, so the manifest has to
carry enough to generate both -- that is why transport, command, and image are
explicit rather than free text.

Apps live *inside* the agent container, never as sidecars (D9): a sidecar puts
the application behind HTTP, so the harness's own bash and file tools can no
longer touch what the app writes. `is_stateful` and `state_dump_command` exist
because of the corresponding constraint on the other side -- a separate verifier
container sees only copied artifacts, so a task that grades application state
must dump it to an artifact path first (SPEC 5.2a).

`RegistryComponent` is the generic publishing record for all four contributable
types (SPEC 8.4). It deliberately does *not* embed a per-kind manifest blob:
kind-specific content is content-addressed in object storage and referenced by
digest, which keeps this table normalized while letting each kind's manifest
evolve on its own schedule.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field

from ge_core.models.common import Digest


class McpTransport(StrEnum):
    """Harbor's `[[environment.mcp_servers]]` transports."""

    STDIO = "stdio"
    SSE = "sse"
    STREAMABLE_HTTP = "streamable-http"


class SecurityReviewState(StrEnum):
    """The SPEC 5.4 two-stage intake.

    `task_scoped` is not an unreviewed backlog item -- it is a terminal, legal
    state. A contributor-supplied MCP server pinned to a commit and built into
    one task's image needs no review, because the blast radius is a task that
    contributor already controls. Review is the price of becoming available to
    everyone else.
    """

    TASK_SCOPED = "task_scoped"
    SUBMITTED = "submitted"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVOKED = "revoked"


class CredentialRequirement(BaseModel):
    """A secret the app needs at run time.

    Declared, never stored. The platform prompts and injects per run, so a
    contributor's key never enters an image and never becomes ours to leak
    (SPEC 5.4).
    """

    env_var: str
    description: str | None = None
    required: bool = True
    #: True when grading depends on a live third-party API. Such tasks are
    #: inherently less reproducible and are flagged at submission (SPEC 5.4).
    third_party_api: bool = False


class McpToolSummary(BaseModel):
    """One tool the server exposes.

    Recorded at review time, not discovered at run time: the manual read of the
    tool surface for destructive or exfiltrating capability is a review step,
    and it needs something durable to point at.
    """

    name: str
    description: str | None = None
    is_destructive: bool = False


class AppDefinition(BaseModel):
    """A curated application in the catalog (SPEC 5.3)."""

    app_id: UUID
    slug: str  # stable id used in task bundles and image cache keys
    name: str
    description: str | None = None
    version: str
    domains: frozenset[str] = Field(default_factory=frozenset)

    # --- provenance: we rebuild from source, never promote a supplied binary ---
    source_repo_url: str
    source_commit: str  # pinned; a new upstream release re-enters review
    license: str
    license_allows_commercial_redistribution: bool = False

    # --- how it runs, mirroring [[environment.mcp_servers]] ---
    transport: McpTransport = McpTransport.STDIO
    command: str | None = None  # stdio
    args: list[str] = Field(default_factory=list)  # stdio
    url: str | None = None  # sse / streamable-http, localhost inside the container
    image_ref: str | None = None  # prebuilt layer, keeps image builds fast
    install_lines: list[str] = Field(default_factory=list)  # appended to Dockerfile
    tools: list[McpToolSummary] = Field(default_factory=list)
    credentials: list[CredentialRequirement] = Field(default_factory=list)

    # --- state, which is what makes an app gradeable ---
    is_stateful: bool = False
    seed_data_digest: Digest | None = None
    #: Run before verification to materialize live state as an artifact the
    #: separate verifier can actually see (SPEC 5.2a).
    state_dump_command: str | None = None
    state_dump_path: str | None = None

    review_state: SecurityReviewState = SecurityReviewState.SUBMITTED
    reviewed_by: str | None = None  # -> User.user_id
    reviewed_at: datetime | None = None
    submitted_by: str | None = None  # -> User.user_id
    created_at: datetime | None = None


class ComponentKind(StrEnum):
    """The contributable component types (SPEC 8.4)."""

    CATALOG_APP = "catalog_app"
    REWARD_FUNCTION = "reward_function"
    HARNESS = "harness"  # rare by design (D7): no platform agent library
    UI_MODULE = "ui_module"
    #: An environment base image's *build context* -- `environment/` plus the
    #: build script (SPEC 5.3e). The component is the source that produces the
    #: image, never the image bytes: a 20.6 GB layer set belongs in a container
    #: registry, and putting it in object storage would make every package
    #: export unusable. `EnvironmentImage` records the identity of what the
    #: build produced.
    ENVIRONMENT_IMAGE = "environment_image"


class ImageDigestSource(StrEnum):
    """Which docker field a resolved image digest came from.

    The distinction is the whole point of resolving, so it is stored rather
    than inferred later: a registry digest is a reference anyone can pull, and
    a local image ID is a hash that means nothing off the machine that built
    it. Recording them as if they were the same thing would let a package claim
    a reproducibility it does not have.

    **`docker image inspect` cannot cleanly tell them apart on a containerd
    image store, which is what made this an enum rather than a boolean.**
    Verified on Docker 29.6.2: `RepoDigests[0]` and `.Id` carry the *same*
    sha256 for a genuinely pulled image (`postgres:16`) and for a purely local
    build (`apex-agents-env:0.2.0`) alike, because that store keys both on the
    manifest digest. So "has a RepoDigest" does not mean "was pushed", and the
    reference's own registry host is the surviving signal -- see
    `EnvironmentImage.registry_host`.
    """

    #: A digest that names bytes obtainable from a registry.
    REGISTRY_DIGEST = "registry_digest"
    #: A content hash local to the machine that built it. Not pullable from the
    #: reference as written. Deliberately conservative: an unqualified Docker
    #: Hub name like `postgres:16` also lands here, because proving it pullable
    #: would need a network call to a registry and this resolution is offline
    #: and deterministic by design. Under-claiming portability is the safe
    #: direction -- the cost is a false warning, and the cost of the opposite
    #: error is a package that fails in the recipient's hands.
    LOCAL_IMAGE_ID = "local_image_id"
    #: The image was declared but is not present locally and could not be
    #: resolved at all. Recorded, never fatal (SPEC 5.3e).
    UNRESOLVED = "unresolved"


class ImageOrigin(StrEnum):
    """Where an environment image came from, and therefore whose it is to fix.

    Two questions have no answer without this field, and both are operational
    rather than academic: *which images must I ship to run this suite*, and
    *which images are ours to patch when a CVE lands*. `digest_source` answers
    neither -- it says whether bytes are pullable, not whether we can rebuild
    them.

    **The axis is rebuildability, not authorship of the bytes.** `imported` and
    `platform` divide on one test: is there a build context in *this repo* that
    produces the image. That is why an upstream base like `python:3.12-slim` is
    `imported` even though no corpus brought it -- we did not build it and we
    cannot rebuild it, which is exactly what a patch decision needs to know.
    The corpus attribution is therefore nullable
    (`EnvironmentImage.imported_from_dataset_id`): *most* imported images
    arrive with a converted corpus, not all of them do.

    **No default, in Python or in the database.** A defaulted origin is a wrong
    answer that looks like an answer -- it would read as a recorded fact and be
    a guess, and the guess is silently load-bearing the first time someone
    filters "ours to patch" and ships the result to a security reviewer.
    """

    #: Came to us built. Not rebuildable from a context in this repo, so a CVE
    #: in it is a conversation with whoever produced it -- re-running the
    #: corpus conversion at best, an upstream release at worst.
    #: `apex-agents-env:0.2.0` is the case that named this value.
    IMPORTED = "imported"
    #: We build and maintain it, from a context under `images/` (SPEC 5.3e
    #: requirement 2). `ge-minimal` and `ge-verifier` today. Ours to patch, and
    #: the only origin for which "rebuild it" is a plan rather than a request.
    PLATFORM = "platform"
    #: Built on demand from a contributor's MCP selection (SPEC 5.4, ticket
    #: 018). Ephemeral in principle and cached by build-spec digest in
    #: practice, so it is rebuildable like `platform` but nobody curates it:
    #: the fix for a bad one is to rebuild from the spec, not to patch bytes.
    #:
    #: **Private to its contributor until they publish it AND the submission
    #: clears security review — both, never either** (R32). Nothing in this
    #: table enforces that today; origin is the field a visibility rule will
    #: read, not the rule. Recorded here because `composed` is the only origin
    #: with a contributor behind it, so it is the only one for which
    #: "who may see this image" is a question at all.
    COMPOSED = "composed"


class ImageBuildStatus(StrEnum):
    """How far a composed image's build got (ticket 018).

    Three values rather than a boolean because "we have not built it yet" and
    "we built it and it failed certification" call for opposite next actions,
    and flattening them would make a spec that has never been attempted
    indistinguishable from one that is known bad.

    **`built` is the only value that means usable.** A composed image that
    fails the five-verb contract check (SPEC 5.3f) lands on `failed` with the
    image row still recorded and `contract_ok = false` on it -- the evidence is
    kept, and the spec is not marked usable. That is a build failure, not a
    task failure.
    """

    #: Resolved and recorded; no image yet.
    PENDING = "pending"
    #: Built and certified against the five-verb contract.
    BUILT = "built"
    #: The build or the certification failed. See `build_error`.
    FAILED = "failed"


class McpSourceKind(StrEnum):
    """Where one MCP component's content comes from (R4, R28).

    R4 says MCPs are chosen from a selector *or* added by GitHub address, and
    R28 spells the second out: a user gives a git repo plus any credentials it
    needs, we clone it and build it into their image. Two kinds, therefore, and
    they pin differently -- which is the only reason this is an enum rather
    than a URL.
    """

    #: A component vendored in this repo's `catalog/mcp/<name>/`, pinned by a
    #: content digest over its tree. The selector's source.
    CATALOG = "catalog"
    #: A git repository pinned by commit SHA. The GitHub-address source. The
    #: commit *is* the content pin, so no separate digest is taken -- and that
    #: is what lets a cache lookup answer without cloning anything.
    GIT = "git"


class RegistryComponent(BaseModel):
    """A published, versioned, content-hashed component.

    One publishing flow for all four kinds. Base images and harnesses are useful
    to anyone running plain Harbor, so the registry is a contribution to the
    open ecosystem rather than only to our platform -- which is what makes
    publishing to it attractive (SPEC 8.4).
    """

    component_id: UUID
    kind: ComponentKind
    org: str
    name: str
    version: str
    digest: Digest  # the manifest + content in object storage
    publisher_id: str  # -> User.user_id
    app_id: UUID | None = None  # set when kind is CATALOG_APP
    description: str | None = None
    license: str | None = None
    is_paid: bool = False  # paid mechanics are post-prototype
    price_usd_cents: int | None = None
    review_state: SecurityReviewState = SecurityReviewState.SUBMITTED
    superseded_by_component_id: UUID | None = None
    created_at: datetime | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.org}/{self.name}"


class ContractVerbStatus(StrEnum):
    """One verb's verdict from a five-verb contract check (SPEC 5.3f, D16).

    Five values rather than a boolean, because a reviewer's next action differs
    for each and collapsing them would lose exactly the distinction that makes
    the check worth running.

    `missing` and `failed` in particular must not be one label. A missing verb
    means an image was never built to this contract, and the fix is a build. A
    failed verb means the executable is there and does the wrong thing, which is
    the more dangerous case: the image looks certifiable and produces tasks that
    grade empty. That is not hypothetical -- `apex-collect` in
    `apex-agents-env:0.2.0` exits 0 and writes nothing when it cannot reach its
    declared output path.
    """

    #: Exercised, and behaved as the contract requires.
    OK = "ok"
    #: No executable at the declared or discovered path.
    MISSING = "missing"
    #: Present, and did the wrong thing when run.
    FAILED = "failed"
    #: Deliberately not exercised (`--skip-mcp`). Never a pass: a run that
    #: skipped a mandatory verb has not certified the image.
    SKIPPED = "skipped"
    #: Not implemented, and allowed not to be. Only ever `import`.
    ABSENT = "absent"
