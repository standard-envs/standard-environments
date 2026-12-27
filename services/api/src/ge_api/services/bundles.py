"""Bundle ingest: parse -> store by digest -> index -> validity gate (SPEC 7).

The flow, and why each step is where it is.

**Two digests, doing two different jobs.** This is the part that is easy to get
wrong, and getting it wrong silently breaks the join between a trial and the
task it ran.

* `tasks.digest` is **Harbor's content hash** -- sha256 over `relpath\\0filehash`
  lines, the algorithm in `harbor/publisher/packager.py`. It is the *identity*.
  Harbor writes exactly this value into every trial's `lock.json` as
  `task.digest`, and it is the `sha256:<hex>` form `DatasetTaskRef` expects. Our
  row therefore converts to a Harbor task reference without translation, which
  is the concrete content of D11 rather than an aspiration.
* `tasks.archive_digest` is **the object-storage address**: sha256 of the
  deterministic tar.gz we pack. It answers "where are the bytes", nothing more.

Computing only the archive digest -- the obvious first move -- produces a value
Harbor never emits, so `trials.task_id` never resolves and content addressing
buys nothing. Verified against a real run: for `harbor/hello-world` the archive
digest, Harbor's packager digest, and the deprecated `Task.checksum` dirhash are
three different numbers. `test_bundles.py::test_digest_matches_harbors_own` pins
ours to Harbor's.

**Re-archive before storing.** The client uploads a tar.gz they packed
themselves, and two contributors packing the same tree get different bytes --
tar records mtimes, uids, and directory order. So the upload is extracted and
re-packed with `LocalFileStorage.archive_dir`, whose output is deterministic.
That keeps the storage address stable for identical content, which is what makes
blob dedup work.

**Parse before storing.** A bundle whose `task.toml` will not parse is not a
task, and indexing it would put a row in `tasks` that nothing can ever run.

**Index is idempotent on digest.** Re-uploading identical bytes returns the
existing row rather than creating a second one, which is what lets a contributor
retry a failed submit without polluting the index.

**The validity gate is honest about what it checked.** Two of the five checks
(canary GUID, schema validity) are answerable from the bundle alone and are
answered here for real. The other three -- nop scores 0.0, oracle scores 1.0,
LLM quality check -- each cost a metered trial and belong to the worker
(SPEC 3.4, 5.5). They are recorded as NULL rather than as `false`, because
"not yet run" and "ran and failed" are different states and the review queue
has to tell them apart. `passed` stays false until all five actually hold.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field, replace
from glob import escape
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import UUID

import pathspec
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import instance_state, set_committed_value

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import Task, TaskDraft, ValidityGateResult
from ge_api.gate_diagnostics import (
    INVALID_TASK_NAME_MESSAGE,
    MISSING_REQUIRED_FILE_MESSAGES,
)
from ge_api.services.lock_order import lock_keys
from ge_api.services.orgs import org_refusals
from ge_api.services.task_runtime import (
    RUNTIME_INDEX_REVISION,
    DeclaredLimits,
    inspect_task_runtime,
)
from ge_api.services.task_taxonomy import (
    ExtractedTaxonomy,
    TaxonomyCandidate,
    extract_taxonomy,
    resolve_taxonomies,
)
from ge_cli_core.harbor.publishable_files import ROOT_FILES, HarborIgnore
from ge_cli_core.harbor.scaffold import instruction_has_canary
from ge_cli_core.harbor.task_identity import qualified_upload_toml
from ge_cli_core.harbor.task_instruction import (
    ROOT_INSTRUCTION,
    has_required_instruction,
)
from ge_cli_core.human_review import ReviewSettings, validate_human_review_metadata
from ge_cli_core.repo_manifest import LAUNCHER, authored_package_task, package_version
from ge_cli_core.secret_scan import task_toml_refusal
from ge_cli_core.team import TEAM_HARNESS, linked_path, plugin_sources
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import (
    DIGEST_FILES,
    REQUIRED_TASK_FILES,
    OpenedBundle,
    derive_bundle,
    open_bundle,
    parse_view,
)
from ge_core.file_digest import sha256_file
from ge_core.gcp_batch.shape import (
    InvalidHostKernelMin,
    parse_host_kernel_min,
    raw_host_kernel_min,
)
from ge_core.gcp_batch.start_sh import _write_members
from ge_core.harbor.image_sources import ImageReferenceBudgetError, ImageSourceError
from ge_core.harbor.launcher_inputs import (
    FrozenLauncherInputs,
    LauncherInputDeclaration,
    render_launcher_inputs,
)
from ge_core.harbor.source_approval import approved_team_images
from ge_core.harbor.task_compose import validate_task_compose
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    REGULAR_MODE,
    LayerEntry,
    digest_bytes,
    encode_layer_manifest,
    tree_entries,
)
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal
from ge_core.ports.runner import TeamExecutionDescriptor
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.task_tree import (
    MAX_EXPANDED_VIEW_BYTES,
    ManifestPath,
    ManifestTree,
    TaskPath,
)

#: Our additive profile table in `task.toml`. SPEC 3.2 still writes it `[ng]`;
#: ruling R30 settles it as `ge`, which `ge_core.models.task` and the `ge` CLI
#: writer both use, and `ge_core.models.task` is the authority here.
PROFILE_TABLE = "ge"

#: Profile files (SPEC 3.2). Presence of each is promoted to a boolean column
#: because "tasks with a golden trajectory" is a filter a lab applies when
#: buying, not a detail on a page.
STRUCTURED_PROMPT_PATH = "prompt/messages.json"
GOLDEN_TRAJECTORY_PATH = "solution/trajectory.jsonl"

#: Files stock Harbor requires. Their absence is a schema failure, not a parse
#: failure -- we still index the bundle, and the gate records why it is not
#: valid.
REQUIRED_FILES = REQUIRED_TASK_FILES


#: Harbor's `DEFAULT_IGNORES`, applied when a bundle has no `.gitignore`.
#: Copied verbatim: a file we hash and they skip produces a different digest,
#: and the symptom is a trial that never resolves to its task.
_DEFAULT_IGNORES = (
    "__pycache__/",
    "*.pyc",
    ".DS_Store",
    "*.swp",
    "*.swo",
    "*~",
)

#: The files Harbor considers publishable, in its order: three single files,
#: then four recursive directories. `steps/` covers per-step instruction, tests,
#: solution, and workdir for multi-step tasks and simply does not exist for
#: single-step ones.
_HASHED_FILES = ("task.toml", "instruction.md", "README.md")
_HASHED_DIRS = ("environment", "tests", "solution", "steps")


def is_harbor_ignored_path(
    relative: str, *, gitignore_lines: list[str] | None = None
) -> bool:
    """Return whether Harbor omits one canonical bundle path from its digest."""
    return _harbor_ignore_spec(gitignore_lines).match_file(relative)


def _harbor_ignore_spec(lines: list[str] | None = None) -> pathspec.PathSpec:
    patterns = list(_DEFAULT_IGNORES) if lines is None else lines
    return pathspec.PathSpec.from_lines("gitignore", patterns)


def collect_hashed_files[P: TaskPath](
    root: P, single: tuple[str, ...] = _HASHED_FILES
) -> list[P]:
    """The files that contribute to a bundle's Harbor digest.

    A faithful reimplementation of `Packager.collect_files`
    (`harbor/publisher/packager.py`). Reimplemented rather than imported so the
    API does not depend on the whole Harbor package to index a bundle -- ge-core
    keeps `harbor` an optional extra for exactly this reason.

    The drift risk that creates is real, and it is covered by a test that pins
    our output against a digest Harbor itself wrote
    (`test_digest_matches_harbors_own`). If Harbor changes the algorithm, that
    test fails rather than trials quietly stopping resolving.
    """
    root = root.resolve()
    files: list[P] = [root / name for name in single if (root / name).is_file()]
    for directory in _HASHED_DIRS:
        target = root / directory
        if target.is_dir():
            files.extend(p for p in target.rglob("*") if p.is_file())

    gitignore = root / ".gitignore"
    lines = (
        gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
        if gitignore.is_file()
        else list(_DEFAULT_IGNORES)
    )
    ignore_spec = _harbor_ignore_spec(lines)
    files = [
        f for f in files if not ignore_spec.match_file(f.relative_to(root).as_posix())
    ]
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    return files


def _outer_digest(
    root: TaskPath,
    file_digest: Callable[[Any, str], str],
    single: tuple[str, ...] = _HASHED_FILES,
) -> str:
    """The manifest-of-per-file-hashes construction, per-file source pluggable.

    Shared by `harbor_content_digest` and `harbor_content_digest_from_entries`.
    """
    resolved = root.resolve()
    outer = hashlib.sha256()
    for path in collect_hashed_files(resolved, single):
        relative = path.relative_to(resolved).as_posix()
        outer.update(f"{relative}\0{file_digest(path, relative)}\n".encode())
    return f"sha256:{outer.hexdigest()}"


def harbor_content_digest(
    root: TaskPath, *, captured_files: Mapping[str, bytes] | None = None
) -> str:
    """Harbor's content hash for a task directory, as `sha256:<hex>`.

    This is the value Harbor records as `task.digest` in every trial's
    `lock.json`, and the form `DatasetTaskRef.digest` requires. It is
    deliberately *not* the hash of an archive: Harbor hashes a manifest of
    per-file hashes, so the digest is independent of how anyone packed the tree.

    Not to be confused with `TrialResult.task_checksum`, which is the
    deprecated `Task.checksum` (a `dirhash` over the directory, bare hex, a
    different value entirely). Harbor's own deprecation notice points at the
    lock digest instead, which is what we join on.
    """

    if isinstance(root, ManifestPath):
        return _outer_digest(root, _manifest_file_digest(root.tree))

    def file_digest(path: Path, relative: str) -> str:
        captured = None if captured_files is None else captured_files.get(relative)
        return (
            sha256_file(path)[0]
            if captured is None
            else hashlib.sha256(captured).hexdigest()
        )

    return _outer_digest(root, file_digest)


def _manifest_file_digest(tree: ManifestTree) -> Callable[[Any, str], str]:
    """Each file's Harbor hash from its manifest entry (an edit hashes its bytes):
    a layer digest is sha256 of the raw file, which is Harbor's per-file hash."""

    def file_digest(_path: Any, relative: str) -> str:
        """The SHA-256 of one file, from its edit or its manifest entry."""
        if relative in tree.edits:
            return hashlib.sha256(tree.edits[relative]).hexdigest()
        entry = tree.entry(relative)
        if entry is None or entry.digest is None:
            raise ValueError(f"no known digest for {relative!r} in entries")
        return entry.digest.removeprefix("sha256:")

    return file_digest


def harbor_content_digest_from_entries(
    root: TaskPath, entries: Sequence[LayerEntry]
) -> str:
    """`harbor_content_digest`, sourcing each file's digest from `entries`.

    `entries` already named every file's digest when `root` was populated
    moments earlier; this costs no second read of any file's content.
    """
    known = {
        entry.path: entry.digest.removeprefix("sha256:")
        for entry in entries
        if not entry.directory and entry.digest is not None
    }

    def file_digest(_path: Path, relative: str) -> str:
        digest = known.get(relative)
        if digest is None:
            raise ValueError(f"no known digest for {relative!r} in entries")
        return digest

    return _outer_digest(root, file_digest)


class BundleError(ValueError):
    """The upload is not a task bundle at all.

    Distinct from "the bundle is invalid": an invalid bundle still gets a row
    and a gate result explaining itself, while this never reaches the database.
    """


class TaskIdentityInAuthoring(BundleError):
    """Immutable ingest cannot mint an identity reserved by another writer."""


class TaskOrgRefused(TaskIdentityInAuthoring):
    """The caller may not add a version under that `org`; the message says why."""


class TaskComposeRefused(BundleError):
    """A task Compose file the runtime would refuse to start; the message says why."""


async def lock_task_identity(session: AsyncSession, org: str, name: str) -> None:
    """Serialize decisions about one Harbor ``org/name`` until transaction end.

    Both immutable bundle ingest and new-task authoring use this lock.  Without
    one shared namespace, two sessions can both observe an unused identity (or
    the same maximum version) and only discover the race as a late unique-key
    failure after writing content to CAS.
    """
    await lock_task_identities(session, [(org, name)])


async def lock_task_identities(
    session: AsyncSession, identities: Iterable[tuple[str, str]]
) -> None:
    """Lock several Harbor identities in (org, name) order, the order shared by every
    caller that collects its identities first, so no two such callers deadlock."""
    await lock_keys(
        session,
        [f"ge:task:{org}/{name}" for org, name in sorted(set(identities))],
        extended=True,
        given_order=True,
    )


@dataclass(slots=True)
class BundleMetadata:
    """The indexed fields and validity-gate inputs of a task bundle."""

    org: str
    name: str
    title: str
    summary: str | None = None
    domain: TaxonomyCandidate | None = None
    category: TaxonomyCandidate | None = None
    difficulty: str | None = None
    #: `[metadata] case`, joined on to pair one case's tasks across graders.
    case_key: str | None = None
    tags: list[str] = field(default_factory=list)
    profile_version: str | None = None
    task_format_version: str | None = None
    has_structured_prompt: bool = False
    has_golden_trajectory: bool = False
    app_slugs: list[str] = field(default_factory=list)
    #: `[environment] docker_image` -- the image the agent runs in. Promoted
    #: because a bundle names an image it does not contain (SPEC 5.3e), so
    #: "what does this need to run" has to be answerable without opening it.
    docker_image: str | None = None
    #: `[verifier.environment] docker_image`. Usually absent: separate-verifier
    #: mode builds the grader from the task's own `tests/` directory, which is
    #: how the per-task rubric gets in.
    verifier_docker_image: str | None = None
    runtime_verifier_environment_mode: str = "shared"
    runtime_has_explicit_steps: bool = False
    runtime_image_policy: str | None = None
    runtime_image_references: list[str] = field(default_factory=list)
    runtime_index_revision: int = RUNTIME_INDEX_REVISION
    review_metadata: dict[str, Any] = field(default_factory=dict)
    declared_limits: DeclaredLimits = field(default_factory=DeclaredLimits)

    # --- gate inputs, answered from the bundle alone ----------------------
    canary_present: bool = False
    schema_valid: bool = False
    schema_errors: list[str] = field(default_factory=list)
    #: Unvalidated declaration from an archived team package.
    launcher_inputs: object = field(default=None, repr=False)

    @property
    def qualified_name(self) -> str:
        return f"{self.org}/{self.name}"


def parse_bundle(
    root: TaskPath,
    *,
    dataset: dict[str, object] | None = None,
    dataset_id: str | None = None,
    review: ReviewSettings | None = None,
    allow_unresolved_review_defaults: bool = False,
) -> BundleMetadata:
    """Read promoted metadata while tolerating Harbor's optional-key variations."""
    task_toml = root / "task.toml"
    if not task_toml.is_file():
        raise BundleError("bundle has no task.toml at its root")

    try:
        raw: dict[str, Any] = tomllib.loads(task_toml.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise BundleError(f"task.toml is not valid TOML: {exc}") from exc

    task_table = raw.get("task") or {}
    qualified = task_table.get("name")
    if not isinstance(qualified, str) or "/" not in qualified:
        raise BundleError(
            "task.toml [task] name must be 'org/name' (Harbor's PackageTaskId shape)"
        )
    org, _, name = qualified.partition("/")

    metadata = raw.get("metadata") or {}
    try:
        validate_human_review_metadata(
            raw,
            review,
            allow_unresolved_review_defaults=allow_unresolved_review_defaults,
        )
    except ValueError as exc:
        raise BundleError(f"invalid human review declaration: {exc}") from exc
    review_metadata = _review_metadata(metadata)
    profile = raw.get(PROFILE_TABLE) or {}
    environment = raw.get("environment") or {}

    errors: list[str] = [
        MISSING_REQUIRED_FILE_MESSAGES[required]
        for required in REQUIRED_FILES
        if not (
            has_required_instruction(root, raw)
            if required == ROOT_INSTRUCTION
            else (root / required).is_file()
        )
    ]
    if not org or not name:
        errors.append(INVALID_TASK_NAME_MESSAGE)

    canary_present = instruction_has_canary(root)
    readmes = {
        path.relative_to(root).as_posix(): path.read_text(
            encoding="utf-8", errors="replace"
        )
        for path in sorted(root.glob("README*"))
        if path.is_file()
    }
    taxonomy = extract_taxonomy(raw, dataset, readmes, dataset_id)

    try:
        parse_host_kernel_min(raw_host_kernel_min(raw))
    except InvalidHostKernelMin as exc:
        raise BundleError(str(exc)) from exc

    # The canonical dry-run uses this parser too. Staging checks Compose structure;
    # launch checks version approval.
    try:
        validate_task_compose(root, allow_privileged_verifier=True)
    except ValueError as exc:
        raise TaskComposeRefused(str(exc)) from exc
    try:
        runtime = inspect_task_runtime(root)
    except ImageSourceError as exc:
        raise BundleError(f"invalid task image source: {exc}") from exc
    except InvalidHostKernelMin as exc:
        raise BundleError(str(exc)) from exc
    tags = _string_list(metadata.get("tags"), task_table.get("keywords"))
    if runtime.has_team:
        tags = [*tags, TEAM_HARNESS]
    launcher_inputs = metadata.get("launcher_inputs")
    if launcher_inputs is not None and not (
        isinstance(root, ManifestPath)
        and runtime.has_team
        and (root / LAUNCHER / "start.sh").is_file()
    ):
        launcher_inputs = None
    return BundleMetadata(
        org=org,
        name=name,
        title=_first_str(task_table.get("title"), metadata.get("title")) or name,
        summary=_first_str(task_table.get("description"), metadata.get("description")),
        domain=taxonomy.domain,
        category=taxonomy.category,
        difficulty=_first_str(metadata.get("difficulty")),
        case_key=metadata_case_key(metadata),
        tags=_semantic_tags(tags),
        profile_version=_first_str(profile.get("profile_version")),
        # Harbor's examples use both spellings; read whichever is present rather
        # than picking a winner they have not picked themselves.
        task_format_version=_first_str(raw.get("version"), raw.get("schema_version")),
        has_structured_prompt=(root / STRUCTURED_PROMPT_PATH).is_file(),
        has_golden_trajectory=(root / GOLDEN_TRAJECTORY_PATH).is_file(),
        app_slugs=_app_slugs(environment, profile),
        docker_image=_first_str(environment.get("docker_image")),
        verifier_docker_image=_first_str(
            ((raw.get("verifier") or {}).get("environment") or {}).get("docker_image")
        ),
        runtime_verifier_environment_mode=runtime.verifier_environment_mode,
        runtime_has_explicit_steps=runtime.has_explicit_steps,
        runtime_image_references=list(runtime.image_references),
        runtime_image_policy=runtime.image_policy,
        review_metadata=review_metadata,
        declared_limits=runtime.declared_limits,
        canary_present=canary_present,
        schema_valid=not errors,
        schema_errors=errors,
        launcher_inputs=launcher_inputs,
    )


async def parse_bundle_off_loop(
    root: TaskPath,
    *,
    dataset: dict[str, object] | None = None,
    dataset_id: str | None = None,
    review: ReviewSettings | None = None,
    allow_unresolved_review_defaults: bool = False,
) -> BundleMetadata:
    """`parse_bundle` in a worker thread: its Compose checks are CPU-bound (16-21 s
    for 256 steps of 64 KiB files), so an async caller's event loop keeps serving."""
    return await asyncio.to_thread(
        parse_bundle,
        root,
        dataset=dataset,
        dataset_id=dataset_id,
        review=review,
        allow_unresolved_review_defaults=allow_unresolved_review_defaults,
    )


def _review_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Keep recognized task-owned review settings for capability queries."""
    selected: dict[str, Any] = {}
    if "human_review" in metadata:
        selected["human_review"] = metadata["human_review"]
    ge = metadata.get("ge")
    if isinstance(ge, dict):
        flags = {
            key: ge[key]
            for key in ("human_review_enabled", "machine_result_role")
            if key in ge
        }
        if flags:
            selected["ge"] = flags
    return {"metadata": selected} if selected else {}


def metadata_case_key(metadata: Mapping[str, Any]) -> str | None:
    """`[metadata] case` as indexed; the runtime backfill reads it through this too."""
    return _first_str(metadata.get("case"))


def _first_str(*candidates: Any) -> str | None:
    """First non-empty string among the candidates."""
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _string_list(*candidates: Any) -> list[str]:
    """Union of the string lists given, order-preserving and deduplicated.

    Order is preserved because tags render in the UI and a set would reshuffle
    them on every read.
    """
    seen: dict[str, None] = {}
    for candidate in candidates:
        if isinstance(candidate, list):
            for item in candidate:
                if isinstance(item, str) and item.strip():
                    seen.setdefault(item.strip(), None)
    return list(seen)


def _semantic_tags(values: list[str]) -> list[str]:
    tags = list(values)
    if any("private-equity-commercial-due-diligence" in tag.casefold() for tag in tags):
        tags.append("commercial-due-diligence")
    return list(dict.fromkeys(tags))


def _words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[a-z0-9]+", value.casefold()))


def infer_dataset_summary(
    name: str,
    description: str | None,
) -> str:
    """Keep source prose or synthesize one bounded deterministic summary."""
    if description is not None and description.strip():
        return description.strip()
    basename = name.rsplit("/", 1)[-1]
    title = " ".join(word.capitalize() for word in _words(basename)) or name
    return f"{title} is a benchmark."


def _app_slugs(environment: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    """Catalog apps the bundle uses.

    Read from `[[environment.mcp_servers]]` -- the apps *are* the MCP server
    entries (D9), so there is no separate list to keep in sync. An explicit
    `[ge] app_slugs` wins when present, since a task may install an app whose
    server name does not match its catalog slug.
    """
    declared = _string_list(profile.get("app_slugs"))
    if declared:
        return declared
    servers = environment.get("mcp_servers")
    if not isinstance(servers, list):
        return []
    return _string_list(
        [entry.get("name") for entry in servers if isinstance(entry, dict)]
    )


def task_toml_app_slugs(content: str) -> tuple[str, ...]:
    """Project app identity from verified task.toml bytes for authoring reads."""
    try:
        raw = tomllib.loads(content)
    except (TypeError, tomllib.TOMLDecodeError) as exc:
        raise BundleError(f"task.toml is not valid TOML: {exc}") from exc
    environment = raw.get("environment") or {}
    profile = raw.get(PROFILE_TABLE) or {}
    if not isinstance(environment, dict) or not isinstance(profile, dict):
        raise BundleError("task.toml environment metadata is invalid")
    return tuple(_app_slugs(environment, profile))


@dataclass(slots=True)
class IngestResult:
    task: Task
    #: Harbor's content digest -- the task's identity, and what trials join on.
    digest: str
    #: Where the bytes live in object storage.
    archive_digest: str
    size_bytes: int
    #: False when this digest was already indexed. The caller turns it into 200
    #: vs 201, which is how a client tells "stored" from "already had it".
    created: bool
    gate: ValidityGateResult


@dataclass(frozen=True, slots=True)
class PreparedBundle:
    """A bundle whose (possibly multi-GB) upload has already finished.

    Exists so `prepare_bundle`'s storage write -- the part whose latency
    scales with bundle size -- can happen before the short, atomic Postgres
    transaction that `index_prepared_bundle` runs. Splitting the two lets a
    caller stage a large upload outside any transaction and only hold one open
    for the fast indexing step.
    """

    metadata: BundleMetadata
    #: Harbor's content digest -- the task's identity, and what trials join on.
    digest: str
    #: Where the bytes live in object storage.
    stored: StoredObject
    #: Catalog identity used to attribute non-mutating match suggestions.
    catalog_dataset_id: str | None = None

    @property
    def archive_digest(self) -> str:
        return self.stored.digest


_PLUGIN_STAMP = re.compile(rb"(?m)^# se-team-plugins-sha256=[a-f0-9]{64}(?:\r?\n|\Z)")


def _unstamped(task: bytes) -> bytes:
    """Remove generated comments after edits, preserving TOML multiline strings."""
    parts = []
    start = 0
    for match in _PLUGIN_STAMP.finditer(task):
        end = match.start()
        if match.end() != len(task):
            try:
                tomllib.loads(task[:end].decode())
            except (ValueError, UnicodeDecodeError):
                continue
        before = task[start:end]
        if before.endswith(b"\n\n") or match.end() == len(task):
            before = before.removesuffix(b"\n")
        parts.append(before)
        start = match.end()
    return b"".join([*parts, task[start:]])


def _archive_plugins(root: Path, sources: tuple[str, ...]) -> list[LayerEntry]:
    """Collect the declared files that the tar writer includes."""
    files: dict[str, LayerEntry] = {}
    for source in sources:
        # The tar writer omits links and absent files. Fingerprint the stored
        # content only. A new admission refusal would violate Code rule 14.
        if linked_path(root, source) or not (root / source).is_dir():
            continue
        for entry in tree_entries(root / source, archive_only=True):
            if not entry.directory:
                path = f"{source}/{entry.path}"
                files[path] = replace(entry, path=path)
    return list(files.values())


async def prepare_bundle(
    storage: ObjectStorage,
    source_dir: Path,
    *,
    layered: bool = True,
    dataset: dict[str, object] | None = None,
    dataset_id: str | None = None,
) -> PreparedBundle:
    """Parse, hash, and store a bundle -- everything before indexing.

    `layered` selects per-file content-addressed storage (SPEC 12, D23) instead
    of one tarball per task. On the apex corpus that is 169.5 GB of logical
    content in 11.32 GB of store -- 15x -- because effectively every byte of a
    task bundle is world content it shares with hundreds of other tasks.

    It is the default because the control plane reads a stored task file by
    file through its manifest and never copies it whole; a `put_dir` tarball
    (`layered=False`, kept for `--no-layers`) cannot be read that way.
    """
    metadata = await parse_bundle_off_loop(
        source_dir, dataset=dataset, dataset_id=dataset_id
    )
    if layered and (
        link := next((p for p in sorted(source_dir.rglob("*")) if p.is_symlink()), None)
    ):
        # A layer manifest holds regular files; its ValueError answered a 500.
        raise BundleError(f"bundle contains a symlink: {link.relative_to(source_dir)}")
    declaration = (source_dir / "task.toml").read_bytes()
    sources = plugin_sources(declaration)
    package = (source_dir / LAUNCHER / "start.sh").is_file()
    if not package and not sources and not _PLUGIN_STAMP.search(declaration):
        digest = harbor_content_digest(source_dir)
        stored = (
            await storage.put_dir_layered(source_dir)
            if layered
            else await storage.put_dir(source_dir)
        )
    elif not layered:
        entries = (
            await asyncio.to_thread(tree_entries, source_dir, archive_only=True)
            if package
            else await asyncio.to_thread(_archive_plugins, source_dir, sources)
        )
        versioned = await asyncio.to_thread(version_plugins, declaration, entries)
        overrides = {"task.toml": versioned}
        digest = harbor_content_digest(source_dir, captured_files=overrides)
        stored = await storage.put_dir(source_dir, overrides=overrides)
    else:
        stored = await storage.put_dir_layered(source_dir)
        async with parse_view(storage, stored.digest) as opened:
            stored = await _store_plugin_version(
                storage, opened, stored, newly_stored=True
            )
            digest = harbor_content_digest(opened.root)
    return PreparedBundle(
        metadata=metadata,
        digest=digest,
        stored=stored,
        catalog_dataset_id=dataset_id,
    )


async def team_bundle_images(
    storage: ObjectStorage,
    archive_digest: str,
    team: TeamExecutionDescriptor,
    selected: dict[str, str],
) -> dict[str, str]:
    """Read the stored Batch admission files and retain the team's selected pins."""
    from ge_api.services.sandbox import GCPBATCH, _admission

    async with _admission(storage, archive_digest, GCPBATCH) as root:
        approved = await asyncio.to_thread(
            approved_team_images, root, archive_digest, team, selected
        )
    return {**approved.task_images, **approved.verifier_images}


def version_plugins(task: bytes, entries: Sequence[LayerEntry]) -> bytes:
    """Bind declared plugins to task.toml, which Harbor includes in its lock digest."""
    original = _unstamped(task)
    if not entries:
        return original
    prefixes = tuple(f"{source}/" for source in plugin_sources(original))
    package = any(entry.path == f"{LAUNCHER}/start.sh" for entry in entries)
    if package:
        original = package_version(
            original,
            (
                (entry.path, entry.digest)
                for entry in entries
                if entry.path != "task.toml"
                and entry.digest is not None
                and not entry.directory
            ),
        )
    if not prefixes:
        return original
    # Harbor versions content. Legacy tar strips executable bits that layers retain.
    files = [
        replace(entry, mode=REGULAR_MODE) if entry.mode != REGULAR_MODE else entry
        for entry in entries
        if not entry.directory and entry.path.startswith(prefixes)
    ]
    if not files:
        return original
    fingerprint = hashlib.sha256(encode_layer_manifest(files)).hexdigest()
    return original + f"\n# se-team-plugins-sha256={fingerprint}\n".encode()


async def _store_plugin_version(
    storage: ObjectStorage,
    opened: OpenedBundle,
    stored: StoredObject,
    *,
    newly_stored: bool = False,
) -> StoredObject:
    """Store a changed declaration and its manifest, reusing every plugin file."""
    task = opened.files["task.toml"]
    declaration = opened.root / "task.toml"
    qualified = declaration.read_bytes()
    versioned = await asyncio.to_thread(version_plugins, qualified, opened.entries)
    if qualified != task and (refusal := task_toml_refusal(len(versioned))):
        raise BundleError(f"after qualifying [task] name: {refusal}")
    if versioned == task:
        return stored
    declaration.write_bytes(versioned)
    derived, _ = await derive_bundle(
        storage, opened.entries, opened.changes(), newly_stored=newly_stored
    )
    added = derived.size_bytes if newly_stored else derived.size_bytes - len(task)
    return StoredObject(
        digest=derived.digest,
        size_bytes=stored.size_bytes + added,
        content_type=CONTENT_TYPE,
    )


async def authored_hashes(
    storage: ObjectStorage, archive_digest: str
) -> tuple[str, str]:
    """Harbor's lock digest and `Task.checksum` of a version's task folder as its owner
    has it, no stamps or launcher, less the files its `.harborignore` rules hide."""
    overrides = f"{LAUNCHER}/task/"
    held = (f"{overrides}{name}" for name in DIGEST_FILES)
    patterns = ("task.toml", "**/.harborignore", *DIGEST_FILES, *held)
    async with open_bundle(storage, archive_digest, patterns) as opened:
        return await asyncio.to_thread(_authored, opened.entries, opened.files)


async def stored_checksum(storage: ObjectStorage, archive_digest: str) -> str:
    """Harbor's `Task.checksum` of a version's folder as it is stored, which a hosted
    run and a pulled task without a launcher run from."""
    async with open_bundle(storage, archive_digest, ("**/.harborignore",)) as opened:
        return await asyncio.to_thread(
            lambda: _folder_checksum(_without_hidden(opened.tree))
        )


def _remap_package_entries(
    entries: tuple[LayerEntry, ...],
    files: Mapping[str, bytes],
    *,
    strict: bool = False,
) -> tuple[tuple[LayerEntry, ...], dict[str, bytes]]:
    """Move `team/launcher/task/*` into the task root and drop `team/launcher/*`;
    *strict* enforces `restore_package`'s duplicate and non-directory checks."""
    overrides = f"{LAUNCHER}/task/"
    launcher_prefix = f"{LAUNCHER}/"
    if not strict:
        remapped_files = {
            path.removeprefix(overrides): raw for path, raw in files.items()
        }
        remapped_entries = tuple(
            replace(entry, path=entry.path.removeprefix(overrides))
            for entry in entries
            if entry.path.startswith(overrides)
            or not entry.path.startswith(launcher_prefix)
        )
        return remapped_entries, remapped_files

    if any(
        entry.path == f"{LAUNCHER}/task" and not entry.directory for entry in entries
    ):
        raise NotADirectoryError(f"{LAUNCHER}/task")
    base_entries = [
        entry
        for entry in entries
        if entry.path != LAUNCHER and not entry.path.startswith(launcher_prefix)
    ]
    base_paths = {entry.path for entry in base_entries}
    base_files = {entry.path for entry in base_entries if not entry.directory}
    known_dirs = {
        parent.as_posix()
        for entry in base_entries
        for parent in list(PurePosixPath(entry.path).parents)[:-1]
    } | {entry.path for entry in base_entries if entry.directory}
    restored_files = {
        path: raw
        for path, raw in files.items()
        if path != LAUNCHER and not path.startswith(launcher_prefix)
    }
    restored_entries = list(base_entries)
    for entry in entries:
        if entry.directory or not entry.path.startswith(overrides):
            continue
        rel = entry.path[len(overrides) :]
        if not rel or rel in base_paths or rel in known_dirs:
            raise ValueError(f"duplicate launcher file: {PurePosixPath(rel).name}")
        for parent in list(PurePosixPath(rel).parents)[:-1]:
            parent_posix = parent.as_posix()
            if parent_posix in base_files:
                raise FileExistsError(parent_posix)
            if parent_posix not in known_dirs:
                restored_entries.append(LayerEntry(parent_posix, directory=True))
                known_dirs.add(parent_posix)
        restored_entries.append(replace(entry, path=rel))
        base_paths.add(rel)
        base_files.add(rel)
        if entry.path in files:
            restored_files[rel] = files[entry.path]
    return tuple(restored_entries), restored_files


def open_launcher_bundle(
    storage: ObjectStorage,
    archive_digest: str,
    launcher_inputs: FrozenLauncherInputs | None,
    patterns: Sequence[str] = ("task.toml",),
) -> AbstractAsyncContextManager[OpenedBundle]:
    """Read the same literal roster files and mirrors at submission and replay."""
    paths = launcher_inputs.selected_paths() if launcher_inputs else set()
    return open_bundle(
        storage,
        archive_digest,
        patterns,
        expand=(lambda _: paths) if paths else None,
        extra_caps={escape(path): MAX_EXPANDED_VIEW_BYTES for path in paths},
    )


async def restored_package_digest(
    storage: ObjectStorage,
    archive_digest: str,
    *,
    expected_stored_digest: str,
    members: Mapping[str, Mapping[str, Any]] | None = None,
    launcher_inputs: FrozenLauncherInputs | None = None,
) -> str | None:
    """Rebuild the package lock digest with the saved ordinary and native edits."""
    overrides = f"{LAUNCHER}/task/"
    held = (f"{overrides}{name}" for name in DIGEST_FILES)
    patterns = ("task.toml", "**/.harborignore", *DIGEST_FILES, *held)
    async with open_launcher_bundle(
        storage, archive_digest, launcher_inputs, patterns
    ) as opened:
        return await asyncio.to_thread(
            _restored_package_digest,
            opened,
            archive_digest,
            expected_stored_digest,
            members or {},
            launcher_inputs,
        )


def _restored_package_digest(
    opened: OpenedBundle,
    archive_digest: str,
    expected_stored_digest: str,
    members: Mapping[str, Mapping[str, Any]],
    launcher_inputs: FrozenLauncherInputs | None,
) -> str | None:
    """Apply native edits before package restoration and ordinary edits after it."""
    if harbor_content_digest(opened.root) != expected_stored_digest:
        return None
    if not (opened.root / LAUNCHER / "start.sh").is_file():
        return None
    entries, files = opened.entries, opened.files
    if "task.toml" not in files:
        return None
    if launcher_inputs is not None:
        edits = render_launcher_inputs(
            opened.root,
            launcher_inputs.declaration,
            task_id=launcher_inputs.task_id,
            archive_digest=archive_digest,
            members=launcher_inputs.members,
            registry_options=launcher_inputs.registry_options(),
        )
        if edits:
            files = {**files, **edits}
            entries = tuple(
                replace(entry, size=len(data), digest=digest_bytes(data))
                if (data := edits.get(entry.path)) is not None
                else entry
                for entry in entries
            )
    restored_entries, restored_files = _remap_package_entries(
        entries, files, strict=True
    )
    task = authored_package_task(restored_files["task.toml"])
    if members:
        roster_tree = ManifestTree(
            (
                LayerEntry("task", directory=True),
                LayerEntry("task/task.toml", size=len(task)),
            ),
            {"task/task.toml": task},
        )
        _write_members(cast(Path, roster_tree.root), members)
        task = roster_tree.edits.get("task/task.toml", task)
    tree = _without_hidden(
        ManifestTree(restored_entries, restored_files, {"task.toml": task})
    )
    return _outer_digest(tree.root, _manifest_file_digest(tree), ROOT_FILES)


def _authored(
    entries: tuple[LayerEntry, ...], files: Mapping[str, bytes]
) -> tuple[str, str]:
    """`authored_hashes` of a stored version's *entries* and the *files* read of it."""
    if any(entry.path == f"{LAUNCHER}/start.sh" for entry in entries):
        entries, files = _remap_package_entries(entries, files)
    # Review finding shown invalid: every version has a `task.toml`, as both push paths
    # refuse a bundle without one.
    task = _unstamped(authored_package_task(files["task.toml"]))
    tree = _without_hidden(ManifestTree(entries, files, {"task.toml": task}))
    # A stored digest leaves out a root `trajectory.json`, which Harbor's own counts.
    digest = _outer_digest(tree.root, _manifest_file_digest(tree), ROOT_FILES)
    return digest, _folder_checksum(tree)


def _without_hidden(tree: ManifestTree) -> ManifestTree:
    """*tree* less the files its `.harborignore` rules hide, and the rules files."""
    if not any(path.endswith(".harborignore") for path in tree.files):
        return tree
    # Review finding shown invalid: the rules have no limit. 10,000 on 10,000 files take
    # 13 s, but 100 on 9,287 take the 1.1 s that 20 do (measured 2026-12-25): it takes a
    # task made to be slow, and this runs off the event loop.
    ignores = HarborIgnore(tree.root)
    kept = (e for e in tree.entries if not ignores.excludes(tree.root / e.path))
    return replace(tree, entries=tuple(kept))


def _folder_checksum(tree: ManifestTree) -> str:
    """Harbor's `Task.checksum` of *tree*, dirhash's SHA-256 over every file's path and
    bytes. A link in the owner's folder makes it miss Harbor's."""
    file_digest = _manifest_file_digest(tree)
    root: dict[str, Any] = {}
    for entry in tree.entries:
        *parents, name = entry.path.split("/")
        if entry.directory:
            continue
        folder = root
        for parent in parents:
            folder = folder.setdefault(parent, {})
        folder[name] = file_digest(None, entry.path)

    def checksum(folder: dict[str, Any]) -> str:
        """One folder's hash, from the sorted name and hash of all it holds."""
        rows = sorted(
            f"data:{held}\0name:{name}"
            if isinstance(held, str)
            else f"dirhash:{checksum(held)}\0name:{name}"
            for name, held in folder.items()
        )
        return hashlib.sha256("\0\0".join(rows).encode()).hexdigest()

    return checksum(root)


async def prepare_stored_bundle(
    storage: ObjectStorage,
    manifest_digest: str,
    *,
    unpacked_bytes: int,
    review: ReviewSettings | None = None,
    uploader_id: str | None = None,
) -> PreparedBundle:
    """Parse and hash a bundle already stored as a layer manifest, reading only
    `PARSE_FILES` (and the Dockerfiles its compose names) into memory."""

    stored = StoredObject(
        digest=manifest_digest, size_bytes=unpacked_bytes, content_type=CONTENT_TYPE
    )
    try:
        async with parse_view(storage, manifest_digest) as opened:
            if (
                uploader_id is not None
                and (raw := opened.files.get("task.toml")) is not None
            ):
                try:
                    qualified = await asyncio.to_thread(
                        qualified_upload_toml, raw, uploader_id
                    )
                except ValueError as exc:
                    raise BundleError(f"invalid task.toml: {exc}") from exc
                if qualified != raw:
                    (opened.root / "task.toml").write_bytes(qualified)
            metadata = await parse_bundle_off_loop(opened.root, review=review)
            stored = await _store_plugin_version(storage, opened, stored)
            digest = harbor_content_digest(opened.root)
    except ImageReferenceBudgetError as exc:
        raise BundleError(f"invalid task image source: {exc}") from exc
    return PreparedBundle(metadata=metadata, digest=digest, stored=stored)


async def index_prepared_bundle(
    session: AsyncSession,
    principal: Principal,
    prepared: PreparedBundle,
    *,
    forked_from_digest: str | None = None,
    provenance: TaskProvenance | None = None,
    persist_taxonomy: bool = False,
    extend_line: bool = False,
    organization_id: UUID | None = None,
) -> IngestResult:
    """Index a stored bundle as a version keyed by Harbor's digest. Fork fields go in
    the insert, which the visibility trigger reads; `extend_line` grows a fork line."""
    (result,) = await index_prepared_bundles(
        session,
        principal,
        [prepared],
        forked_from_digest=forked_from_digest,
        provenance=provenance,
        persist_taxonomy=persist_taxonomy,
        extend_line=extend_line,
        organization_id=organization_id,
    )
    return result


def _named(
    org: sa.ColumnExpressionArgument[str],
    name: sa.ColumnExpressionArgument[str],
    pairs: Sequence[tuple[str, str]],
) -> sa.ColumnElement[bool]:
    """Whether `(org, name)` is one of *pairs*, in one bind per column."""
    return in_arrays(
        (org, name),
        text_array(pair[0] for pair in pairs),
        text_array(pair[1] for pair in pairs),
    )


def identity_versions(pairs: Sequence[tuple[str, str]]) -> sa.Select[tuple[UUID]]:
    """Every version of *pairs*: indexing one supersedes its newest and may re-index any
    other's digest, so a batch locks them all as written before member rows."""
    return sa.select(Task.task_id).where(_named(Task.org, Task.name, pairs))


# The one indexer, which `index_prepared_bundle` calls with one bundle; moving it out
# would give #2850 a second purpose, and its PR body gives the size reason (Git rule 3).
async def index_prepared_bundles(
    session: AsyncSession,
    principal: Principal,
    prepared: Sequence[PreparedBundle],
    *,
    forked_from_digest: str | None = None,
    provenance: TaskProvenance | None = None,
    persist_taxonomy: bool = False,
    extend_line: bool = False,
    member_families: Collection[tuple[str, str]] = (),
    organization_id: UUID | None = None,
) -> list[IngestResult]:
    """`index_prepared_bundle` for distinct identities, a statement a step, raising as
    it would on the first refused one; locks *member_families* a caller locks later."""
    # Identities and digests arrive distinct: `_validate_manifest` refuses a repeated
    # harbor_name, and `_validate_task_snapshot` binds it to task.toml, which is hashed.
    pairs = [(item.metadata.org, item.metadata.name) for item in prepared]
    await lock_task_identities(session, pairs)

    occupied: set[tuple[str, str]] = set()
    if forked_from_digest is not None and not extend_line:
        occupied = set(
            (
                await session.execute(
                    sa.select(Task.org, Task.name).where(
                        _named(Task.org, Task.name, pairs)
                    )
                )
            ).tuples()
        )
    drafted = set(
        (
            await session.execute(
                sa.select(TaskDraft.org, TaskDraft.name).where(
                    _named(TaskDraft.org, TaskDraft.name, pairs),
                    TaskDraft.base_task_id.is_(None),
                    ~sa.exists().where(
                        Task.source_draft_revision_id == TaskDraft.current_revision_id,
                    ),
                )
            )
        ).tuples()
    )
    existing = {
        task.digest: task
        for task in await session.scalars(
            sa.select(Task).where(
                Task.digest == sa.any_(text_array(item.digest for item in prepared))
            )
        )
    }
    # Only a fork kept in its parent's org skips membership; a chosen org does not.
    parent_org = (
        await session.scalar(
            sa.select(Task.org).where(Task.digest == forked_from_digest).limit(1)
        )
        if forked_from_digest is not None
        else None
    )
    # Org decisions stop at the first bundle refused before them, as one call each did.
    blocked = next(
        (i for i, pair in enumerate(pairs) if pair in occupied or pair in drafted),
        len(pairs),
    )
    asked = [item for item in prepared[:blocked] if item.digest not in existing]
    refusals = dict(
        zip(
            (item.digest for item in asked),
            await org_refusals(
                session,
                principal.user_id,
                [
                    (
                        item.metadata.org,
                        item.metadata.name,
                        parent_org == item.metadata.org,
                    )
                    for item in asked
                ],
            ),
            strict=True,
        )
    )
    for item, pair in zip(prepared, pairs, strict=True):
        if pair in occupied:
            raise TaskIdentityInAuthoring(
                f"task identity {item.metadata.qualified_name!r} is unavailable"
            )
        if pair in drafted:
            raise TaskIdentityInAuthoring(
                f"task identity {item.metadata.qualified_name!r} "
                "has an open new-task draft"
            )
        if (refusal := refusals.get(item.digest)) is not None:
            raise TaskOrgRefused(refusal)
    repairs = [
        existing[item.digest]
        for item in prepared
        if item.digest in existing
        and TEAM_HARNESS in item.metadata.tags
        and TEAM_HARNESS not in existing[item.digest].tags
    ]
    if member_families or repairs:
        # Take all member locks after the identity and org locks, before writes.
        await lock_and_tag_teams(
            session,
            repairs,
            tasks=[
                *(task.task_id for task in existing.values()),
                *await session.scalars(identity_versions(pairs)),
            ],
            families=[*pairs, *member_families],
        )

    gates = {
        gate.task_id: gate
        for gate in (
            await session.scalars(
                sa.select(ValidityGateResult).where(
                    ValidityGateResult.task_id
                    == sa.any_(uuid_array(task.task_id for task in existing.values()))
                )
            )
            if existing
            else ()
        )
    }
    fresh = [item for item in prepared if item.digest not in existing]
    # Version is a label, not the identity: one past the newest indexed under this
    # (org, name), so it stays a dense 1..N sequence a human can talk about.
    newest = {
        (row.org, row.name): row
        for row in (
            await session.execute(
                sa.select(
                    Task.org,
                    Task.name,
                    Task.version,
                    Task.forked_from_digest,
                    Task.provenance,
                )
                .where(
                    _named(
                        Task.org,
                        Task.name,
                        [(item.metadata.org, item.metadata.name) for item in fresh],
                    )
                )
                .distinct(Task.org, Task.name)
                .order_by(Task.org, Task.name, Task.version.desc())
            )
            if fresh
            else ()
        )
    }

    # Only a canonical dataset publication persists terms into the shared vocabulary.
    # Review finding shown invalid: later tasks of a raw pair get no
    # suggestion row, as on main, where the first task's new term made each later task
    # an exact match (`resolve_taxonomy`). One resolution per pair writes the same rows.
    def labels_of(item: PreparedBundle) -> tuple[str | None, ...]:
        """The raw pair, with its dataset, that one taxonomy resolution answers."""
        domain, category = item.metadata.domain, item.metadata.category
        return (
            item.catalog_dataset_id,
            domain.raw_value if domain else None,
            category.raw_value if category else None,
        )

    firsts: dict[tuple[str | None, ...], PreparedBundle] = {}
    for item in fresh:
        firsts.setdefault(labels_of(item), item)
    answers = await resolve_taxonomies(
        session,
        [
            (
                ExtractedTaxonomy(
                    domain=item.metadata.domain, category=item.metadata.category
                ),
                item.catalog_dataset_id,
                item.metadata.qualified_name,
            )
            for item in firsts.values()
        ],
        persist=persist_taxonomy,
    )
    resolved = dict(zip(firsts, answers, strict=True))
    created: dict[str, Task] = {}
    for item in fresh:
        metadata = item.metadata
        taxonomy = resolved[labels_of(item)]
        prior = newest.get((metadata.org, metadata.name))
        # A new version stays on its fork's line, as a saved draft's does (`review.py`).
        # Review (#1338): a dataset publish onto a fork's name would land private here,
        # but no fork line holds a dataset member or a canonical row (269 lines,
        # 2026-10-31).
        lineage = forked_from_digest or (prior.forked_from_digest if prior else None)
        # A fork's new version keeps its provenance. Only the caller's own is an import,
        # so only it writes a state below.
        kept = prior.provenance if prior and prior.forked_from_digest else None
        line_provenance = provenance if provenance is not None else kept
        created[item.digest] = Task(
            org=metadata.org,
            name=metadata.name,
            version=prior.version + 1 if prior else 1,
            digest=item.digest,
            archive_digest=item.stored.digest,
            contributor_id=principal.user_id,
            organization_id=organization_id,
            title=metadata.title,
            summary=metadata.summary,
            domain=taxonomy.domain,
            category=taxonomy.category,
            difficulty=metadata.difficulty,
            case_key=metadata.case_key,
            review_metadata=metadata.review_metadata,
            tags=metadata.tags,
            profile_version=metadata.profile_version,
            task_format_version=metadata.task_format_version,
            has_structured_prompt=metadata.has_structured_prompt,
            has_golden_trajectory=metadata.has_golden_trajectory,
            app_slugs=metadata.app_slugs,
            runtime_verifier_environment_mode=(
                metadata.runtime_verifier_environment_mode
            ),
            runtime_has_explicit_steps=metadata.runtime_has_explicit_steps,
            runtime_image_references=metadata.runtime_image_references,
            runtime_image_policy=metadata.runtime_image_policy,
            runtime_index_revision=metadata.runtime_index_revision,
            **asdict(metadata.declared_limits),
            forked_from_digest=lineage,
            **({} if line_provenance is None else {"provenance": line_provenance}),
            # An import writes its provenance's state; a fork is a copy, not an import.
            **(
                {"state": provenance.imported_state}
                if provenance is not None and forked_from_digest is None
                else {}
            ),
        )
    session.add_all(created.values())
    await session.flush()
    await _supersede(session, [task for task in created.values() if task.version > 1])

    results: list[IngestResult] = []
    refreshed_ids: list[UUID] = []
    for item in prepared:
        if (task := existing.get(item.digest)) is not None:
            _refresh_indexed(task, item.metadata)
            refreshed_ids.append(task.task_id)
            gate = gates.get(task.task_id)
            if gate is None:  # pragma: no cover -- ingest always writes one
                gate = _gate_row(session, task, item.metadata)
        else:
            task = created[item.digest]
            gate = _gate_row(session, task, item.metadata)
            if (
                item.metadata.launcher_inputs is not None
                and provenance is None
                and task.forked_from_digest is None
            ):
                _register_launcher_inputs(task, item.metadata.launcher_inputs)
        results.append(
            IngestResult(
                task=task,
                digest=item.digest,
                archive_digest=item.stored.digest,
                size_bytes=item.stored.size_bytes,
                created=item.digest in created,
                gate=gate,
            )
        )
    await session.flush()
    if refreshed_ids:
        from ge_api.services.canonical_task_counts import (
            refresh_canonical_member_readiness,
        )

        await refresh_canonical_member_readiness(session, refreshed_ids)
    return results


def _register_launcher_inputs(task: Task, inputs: object) -> None:
    """Bind valid launcher metadata to the new task row and its stored archive."""
    try:
        declaration = LauncherInputDeclaration.model_validate(
            {
                "task_id": task.task_id,
                "archive_digest": task.archive_digest,
                "inputs": inputs,
            }
        )
    except ValidationError:
        return
    task.launcher_input_declaration = declaration.model_dump(mode="json")


async def lock_and_tag_teams(
    session: AsyncSession,
    repairs: Sequence[Task],
    *,
    tasks: Sequence[UUID] = (),
    families: Sequence[tuple[str, str]] = (),
) -> None:
    """Lock the batch before rereading labels that concurrent edits may change."""
    from ge_api.services.canonical_task_counts import lock_task_writes

    await lock_task_writes(
        session, tasks=tasks or [row.task_id for row in repairs], families=families
    )
    if not repairs:
        return
    stored = await session.scalars(
        sa.select(Task)
        .where(Task.task_id == sa.any_(uuid_array(row.task_id for row in repairs)))
        .execution_options(populate_existing=True)
    )
    for task in stored:
        if TEAM_HARNESS not in task.tags:
            task.tags = [*task.tags, TEAM_HARNESS]


def _refresh_indexed(task: Task, metadata: BundleMetadata) -> None:
    """Rewrite what an already indexed digest derives from its bundle's metadata."""
    task.review_metadata = metadata.review_metadata
    task.runtime_verifier_environment_mode = metadata.runtime_verifier_environment_mode
    task.runtime_has_explicit_steps = metadata.runtime_has_explicit_steps
    task.runtime_image_references = metadata.runtime_image_references
    task.runtime_image_policy = metadata.runtime_image_policy
    task.runtime_index_revision = metadata.runtime_index_revision
    metadata.declared_limits.retain(task)


async def _supersede(session: AsyncSession, tasks: Sequence[Task]) -> None:
    """Point each task's previous version at it, so the catalog shows one current row
    per task without a window function, and carry a fork's `follow_origin` forward."""
    if not tasks:
        return
    plan = sa.select(
        sa.func.unnest(text_array(task.org for task in tasks)).label("org"),
        sa.func.unnest(text_array(task.name for task in tasks)).label("name"),
        sa.func.unnest(
            sa.literal([task.version - 1 for task in tasks], sa.ARRAY(sa.Integer))
        ).label("version"),
        sa.func.unnest(uuid_array(task.task_id for task in tasks)).label("task_id"),
    ).subquery()
    # A comprehension, since `dict(result)` takes a Result's `keys()` for a mapping's.
    carried = {
        task_id: follow_origin
        for task_id, follow_origin in (
            await session.execute(
                sa.update(Task)
                .where(
                    Task.org == plan.c.org,
                    Task.name == plan.c.name,
                    Task.version == plan.c.version,
                )
                .values(superseded_by_task_id=plan.c.task_id)
                .returning(plan.c.task_id, Task.follow_origin)
                .execution_options(synchronize_session=False)
            )
        ).tuples()
    }
    # The UPDATE refreshed no loaded object, so `set_committed_value` updates the ones
    # the session holds; one not loaded, or expired, reads the column on next access.
    successor: dict[tuple[object, ...], UUID] = {
        (task.org, task.name, task.version - 1): task.task_id for task in tasks
    }
    for loaded in list(session.identity_map.values()):
        if not isinstance(loaded, Task):
            continue
        held = instance_state(loaded).dict
        key = (held.get("org"), held.get("name"), held.get("version"))
        if key in successor:
            set_committed_value(loaded, "superseded_by_task_id", successor[key])
    for task in tasks:
        if (
            task.forked_from_digest is not None
            and carried.get(task.task_id) is not None
        ):
            task.follow_origin = carried[task.task_id]


async def ingest_bundle(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    source_dir: Path,
    *,
    layered: bool = True,
    forked_from_digest: str | None = None,
    provenance: TaskProvenance | None = None,
) -> IngestResult:
    """Store a bundle and index one row per version.

    The compatible composition of `prepare_bundle` (store) and
    `index_prepared_bundle` (index) -- kept as one call for every existing
    caller that has no reason to split staging a large upload from the short
    transaction that indexes it. See those two docstrings for what each half
    actually does; `layered`, `forked_from_digest`, and `provenance` are
    exactly their arguments of the same names.
    """
    prepared = await prepare_bundle(storage, source_dir, layered=layered)
    return await index_prepared_bundle(
        session,
        principal,
        prepared,
        forked_from_digest=forked_from_digest,
        provenance=provenance,
    )


# Review finding shown invalid: `_write_gate` is not dead code, since
# `private_versions.py` and `test_gate.py` call it and `gate.py` reads the gate row.
async def _write_gate(
    session: AsyncSession, task: Task, metadata: BundleMetadata
) -> ValidityGateResult:
    """Record a task's gate row (`_gate_row`) and flush it."""
    gate = _gate_row(session, task, metadata)
    await session.flush()
    return gate


def _gate_row(
    session: AsyncSession, task: Task, metadata: BundleMetadata
) -> ValidityGateResult:
    """Add the two checks answerable without running anything; the caller flushes.
    Trial columns stay NULL, not 0, until a trial runs: a 0 would claim one ran."""
    gate = ValidityGateResult(
        task_id=task.task_id,
        digest=task.digest,
        canary_present=metadata.canary_present,
        schema_valid=metadata.schema_valid,
        quality_check_passed=False,
        quality_check_notes=(
            "; ".join(metadata.schema_errors) if metadata.schema_errors else None
        ),
        checked_at=None,
    )
    session.add(gate)
    return gate


def archive_dir(source: Path) -> bytes:
    """Deterministic tar.gz of a directory.

    Re-exported from `ge_core` so callers and tests have one packer, and so the
    digest a test computes is the digest the server will compute.
    """
    return LocalFileStorage.archive_dir(source)
