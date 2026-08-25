"""Writer half of the V1 canonical dataset envelope.

M1 reads a canonical envelope and M2/M3 publish it; until now the only thing
that *wrote* one lived in `services/api/tests/harbor_dataset_test_support.py`,
where no production caller could reach it. The curator needs exactly these
three primitives -- content-addressed object writes, the canonical manifest
serialisation, and the digest spelling both share -- so they move here rather
than being reimplemented alongside.

The byte-for-byte contract is load-bearing: every M1/M2/M3 fixture digest is a
pinned receipt from a real acceptance run, so the two-level object fanout, the
RFC 8785 canonicalisation, and the single trailing LF are all part of the
format rather than incidental formatting.

`curate_dataset` turns a strict Harbor dataset tree into that envelope. Its one
structural idea is that the envelope's task trees are hardlinks into its own
object store: the `apex-agents` corpus is 169.50 GB of logical content over
85,218 files that shares roughly 11.8 GB of distinct bytes, so an envelope that
copied would need disk nobody has, and one that deduplicated would present the
importer with something that is not a Harbor tree. Linking gives both.

**Deduplication is keyed on content digest and never on `st_nlink`.** The SMB
export holding the corpus reports `st_nlink == 1` for every one of those
85,218 files even though the byte totals prove the sharing is real
(`find tasks -type f -links +1` returns 0). A link-count implementation would
upload 169.50 GB and report success.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import time
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import rfc8785
from pydantic import BaseModel, ConfigDict, ValidationError

from ge_api.services.bundles import BundleError, harbor_content_digest, parse_bundle

# The private names below are imported rather than reimplemented on purpose.
# Every one of them is an algorithm the importer re-derives and compares against
# what the curator declared -- path rules, topology projection, manifest
# invariants, stat identity, short-write handling. A second copy of any of them
# is a value that agrees today and disagrees after one edit, with the symptom
# arriving as a refusal in a different milestone.
from ge_api.services.harbor_dataset_import import (
    MANIFEST_NAME,
    AppComponent,
    AppCredential,
    AppDefinition,
    AppRecord,
    AppTool,
    ConversionFailure,
    ConversionRecord,
    ConverterRecord,
    DatasetRecord,
    FailureCategory,
    HarborDatasetManifestV1,
    HarborRecord,
    ImportLimits,
    LocalManifestReader,
    ObjectRecord,
    ProvenanceRecord,
    SourceRevision,
    TaskRecord,
    TaskResources,
    TopologyRecord,
    ValidationRecord,
    _Refusal,
    _relative_parts,
    _same_stat,
    _topology,
    _validate_manifest,
    _write_all,
)
from ge_api.services.image_spec import directory_digest
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    LayerManifestError,
    digest_bytes,
    encode_layer_manifest,
    tree_resources,
)

__all__ = [
    "MANIFEST_NAME",
    "CuratedApp",
    "CuratedCredential",
    "CuratedEnvelope",
    "CuratedTool",
    "CurationFile",
    "CurationGap",
    "CurationMetrics",
    "CurationRefused",
    "VENDORED_SOURCE_COMMIT",
    "curate_dataset",
    "curation_gap",
    "digest_bytes",
    "read_curation_file",
    "write_manifest",
    "write_object",
]

#: The curator is its own converter and its own validator: nothing else touched
#: these bytes between the strict tree and the envelope, so naming a third party
#: in either record would be a claim about work that did not happen.
CURATOR_NAME = "ge-harbor-dataset-curate"
CURATOR_VERSION = "1.0.0"

#: Harbor's own dataset descriptor, and the only file the curator reads outside
#: a task tree. Its `[[tasks]]` order is the ordinal order.
DATASET_TOML = PurePosixPath("tasks/dataset.toml")

_CHUNK = 1024 * 1024
_STAGING = ".curate-staging"

#: Emitted directories are chmod'ed rather than left to the umask. Directory
#: entries carry no mode in a layer manifest and `harbor_content_digest` hashes
#: files only, so this changes no digest -- but two machines with different
#: umasks should not produce envelopes that differ on disk.
_DIR_MODE = 0o755

_ObjectKind = Literal["blob", "layered_manifest", "archive", "evidence", "diagnostic"]


class CurationRefused(Exception):
    """The curator will not emit an envelope for this input.

    Refusal rather than a default, everywhere: a field that is neither observed
    in the corpus nor declared by a human is a gap somebody has to close, and an
    envelope that papers over it is an envelope whose provenance is fiction.
    """

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class _Unconvertible(Exception):
    """One member could not be converted. The other 479 still can.

    The distinction `CurationRefused` cannot make. A refusal is about the run:
    a curation file with a gap, a resource limit, a source tree moving under
    the walk -- nothing downstream of it is trustworthy, so nothing downstream
    of it happens. This is about one member: the corpus is what it is, the
    member is not convertible, and an envelope that silently dropped it would
    be indistinguishable from one whose converter has a bug. It becomes a
    `ConversionFailure` in the manifest with a category from V1's closed list
    and a diagnostic object stating what was actually wrong.
    """

    def __init__(self, category: FailureCategory, detail: str) -> None:
        self.category: FailureCategory = category
        self.detail = detail
        super().__init__(f"{category}: {detail}")


class _CuratedModel(BaseModel):
    """Closed, strict, frozen: the three properties that make a file auditable.

    `extra="forbid"` is the one that earns its keep. A curation file is edited
    by hand next to a secret store, and a `value = "sk-live-..."` beside a
    credential's `env_var` is the mistake this whole shape exists to make
    impossible -- the key is rejected rather than carried, and
    `read_curation_file` reports the key without echoing what was in it.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class CuratedTool(_CuratedModel):
    """One tool a human read the server source for.

    `is_destructive` is a *proposal* until `review` says otherwise (M3 ruling
    3: the destructive review stays manual). `rationale` is what the reviewer
    read, in one line, so the principal confirming the flag is confirming an
    argument rather than a boolean.
    """

    name: str
    description: str | None = None
    is_destructive: bool
    rationale: str = ""
    review: Literal["pending", "confirmed"] = "pending"


class CuratedCredential(_CuratedModel):
    """A credential's *name*. There is nowhere here to put its value."""

    env_var: str
    description: str | None = None
    required: bool
    third_party_api: bool


class CuratedApp(_CuratedModel):
    """One unknown app, as far as a human was able to state it.

    Every field a strict Harbor tree cannot supply is here, and each one
    defaults to the value that means "nobody has said" -- `""` for a string,
    `None` for a list. That is deliberate: the default is a refusal, not a
    guess. `curation_gap` turns it into the field's own name, so the operator
    is told what to go and find out rather than being handed an envelope whose
    provenance was invented for them.

    `component_path` is the human's half of the server-to-source-tree mapping.
    It is stated rather than derived because `environment/mcps/fmp` holds both
    `fmp_server` and an undeclared `auth_server`; `curate_dataset` verifies the
    stated path really does contain `mcp_servers/<server name>`.

    `origin` decides which provenance an app owes (principal ruling,
    2026-08-25). `user_published` is an MCP somebody adds from a git repo, and
    it owes the full four -- repository, commit, license, install lines -- plus
    a signed destructive-tool review. `vendored` is an app that ships inside
    the dataset, as APEX's eleven do under `environment/mcps/`: its provenance
    is the release that vendored it, its identity is `source_tree_digest` over
    the tree the curator actually shipped, and no upstream commit exists to
    demand. Both still owe a dump contract when stateful, because that
    requirement is about the app's behaviour rather than about where it came
    from.
    """

    identity: str
    slug: str
    version: str
    origin: Literal["vendored", "user_published"]
    component_path: str
    description: str | None = None
    source_repo_url: str = ""
    source_commit: str = ""
    source_tree_digest: str = ""
    license_expression: str = ""
    install_lines: list[str] | None = None
    is_stateful: bool
    seed_data_digest: str | None = None
    state_dump_command: str = ""
    state_dump_path: str = ""
    tools: list[CuratedTool] | None = None
    credentials: list[CuratedCredential] | None = None
    reviewed_by: str = ""
    reviewed_at: str = ""


class CurationFile(BaseModel):
    """The declarations a strict Harbor tree does not carry.

    `harbor` and `provenance` are the manifest's own record types rather than
    parallel shapes, so a curation file that parses is a curation file whose
    values the manifest can hold -- the validation happens once, where the
    human wrote it. Neither has a default: a dataset whose provenance nobody
    stated is exactly the case this file exists to refuse.

    `apps` is keyed by the server name as `[[environment.mcp_servers]]`
    declares it, because that name is the only join the corpus offers.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    harbor: HarborRecord
    provenance: ProvenanceRecord
    apps: dict[str, CuratedApp] = {}


@dataclass(frozen=True, slots=True)
class CurationGap:
    """The first thing missing from one app, and why that is not enough."""

    field: str
    reason: str


#: A git commit, spelled the way V1's `AppDefinition.source_commit` spells it.
#: Declared commits are used as-is (M3 ruling 3) -- nothing here resolves a tag,
#: a branch, or a short hash against a remote -- so the shape is all that can be
#: checked, and checking it here beats discovering it at publication time.
_COMMIT = re.compile(r"^[0-9a-f]{40}$")

#: A content digest, spelled the way V1's `Digest` spells it. `tasks/dataset.toml`
#: declares one per member, and the *shape* is the only part of that declaration
#: the curator enforces: a well-formed declaration that disagrees with the tree
#: is recorded as `declared_digest_stale` evidence (every member of the real
#: `apex-agents` mount is exactly that, because the worlds are unpacked into
#: `environment/` after `harbor add` wrote the digests), while a declaration that
#: is not a digest at all cannot describe any tree and is a conversion failure.
_DECLARED_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

#: `environment/runtime/apex-mcp`, the bash shim Harbor's four-field MCP
#: declaration forces the corpus to carry: `[[environment.mcp_servers]]` has no
#: `cwd` and no `env`, so per-server environment lives in a `case` arm here. An
#: arm exporting STATE_LOCATION or HAS_STATE is the corpus stating that server
#: keeps state across a trial, which is the only thing on disk that speaks to
#: `is_stateful` at all.
STATE_SHIM = PurePosixPath("environment/runtime/apex-mcp")

_SHIM_ARM = re.compile(
    r"^[ \t]*(?P<name>[A-Za-z0-9_]+)\)(?P<body>.*?);;", re.DOTALL | re.M
)

_TREE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

#: What a vendored app publishes as `AppDefinition.source_commit`. V1 requires
#: forty hex characters and the corpus records no upstream commit for the trees
#: it vendors -- `environment/agent/Dockerfile` names the repository and the
#: license and stops there. Git's own null object id is the one value of that
#: shape that cannot be mistaken for a revision: `git checkout 000...0` fails
#: loudly rather than landing on the wrong tree, where a release revision
#: borrowed from `portfolio.toml` would resolve to something real and wrong.
#: The byte-exact identity lives in `AppComponent.digest`, which the curator
#: computes from the tree it actually shipped.
VENDORED_SOURCE_COMMIT = "0" * 40


def curation_gap(app: CuratedApp) -> CurationGap | None:
    """The first field a human still has to fill in, or `None` if there is none.

    The order is fixed rather than incidental. A curator run over 480 tasks
    reports one gap, and an operator fixing gaps one at a time needs the same
    input to name the same field every time -- a set iteration order that
    reshuffles between runs turns "fix the thing it named" into a guessing
    game.

    Absence is the only signal, and it is spelled twice: `""` for a string,
    `None` for a list. The distinction matters for `install_lines` and `tools`,
    where `None` means nobody has looked yet and the empty list is a stated
    fact -- a resources-only server really does expose no tools. A file cannot
    state "no tools" by omission.

    What an app owes depends on `origin`. A `user_published` MCP owes the four
    source fields and a signed review; a `vendored` one owes neither an
    upstream commit nor a signature, because its provenance is the dataset
    release and its destructive proposals are recorded for a principal to
    confirm rather than gating the envelope. No value is ever supplied here --
    an origin changes which questions are asked, never what the answers are.
    """
    for field in ("identity", "slug", "version", "component_path"):
        if not getattr(app, field):
            return CurationGap(field, "not stated in the curation file")
    if not app.source_repo_url:
        return CurationGap("source_repo_url", "no source repository is recorded")
    if not app.source_repo_url.startswith("https://"):
        # The stated value is deliberately not echoed: an https URL can carry a
        # token in its userinfo, and a refusal message travels further than the
        # file does.
        return CurationGap("source_repo_url", "the source repository must be https")
    if app.source_commit and not _COMMIT.match(app.source_commit):
        return CurationGap(
            "source_commit", "must be 40 lowercase hex characters, or absent"
        )
    if app.origin == "user_published" and not app.source_commit:
        return CurationGap("source_commit", "no 40-character source commit is recorded")
    if app.source_tree_digest and not _TREE_DIGEST.match(app.source_tree_digest):
        return CurationGap("source_tree_digest", "must be sha256:<64 hex>, or absent")
    if not app.license_expression:
        return CurationGap("license_expression", "no license expression is recorded")
    if app.install_lines is None:
        return CurationGap("install_lines", "not stated in the curation file")
    if not app.install_lines:
        # V1's completeness gate refuses an app with no install lines, so an
        # empty list here would pass this gate and fail `_validate_manifest`
        # with a diagnostic pointing at the manifest instead of at the file.
        return CurationGap(
            "install_lines",
            "V1 requires at least one line; for a vendored app, the build step "
            "that installs it into the image",
        )
    if app.tools is None:
        return CurationGap("tools", "the tool surface has not been enumerated")
    names = [tool.name for tool in app.tools]
    if len(set(names)) != len(names):
        return CurationGap("tools", "two tools share a name")
    if app.credentials is None:
        return CurationGap(
            "credentials", "the credential surface has not been enumerated"
        )
    variables = [credential.env_var for credential in app.credentials]
    if len(set(variables)) != len(variables):
        return CurationGap("credentials", "two credentials share an env_var")
    if app.is_stateful:
        for field in ("state_dump_command", "state_dump_path"):
            if not getattr(app, field):
                return CurationGap(field, "a stateful app needs a dump contract")
    if (
        app.origin == "user_published"
        and app.tools
        and (
            not app.reviewed_by
            or not app.reviewed_at
            or any(tool.review != "confirmed" for tool in app.tools)
        )
    ):
        return CurationGap(
            "tools_reviewed_by",
            "the destructive-tool review is manual and is not signed and dated",
        )
    return None


def _validation_detail(exc: ValidationError) -> str:
    """Name the offending keys without repeating what was in them.

    `str(ValidationError)` renders `input_value=...` for every error. For a
    curation file that means one pasted credential is copied into the refusal
    message, the operator's terminal, and whatever log caught the exception --
    which is a worse outcome than the mistake that caused it. Only `loc` and
    `msg` are read here, and neither carries the input.
    """
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        for error in exc.errors(include_url=False)
    )


#: The manifest fields that are genuinely nullable in V1, per table. TOML has no
#: null literal, so a file has to spell "absent" some other way, and the rest of
#: a curation file already spells "nobody stated this" as `""`. Only these three
#: are normalised, and only inside these two tables: an empty string anywhere
#: else keeps meaning what it means everywhere else, which is a refusal.
_NULLABLE = {
    "harbor": ("source_commit",),
    "provenance": ("license_source", "source_digest"),
}


def read_curation_file(path: Path | str) -> CurationFile:
    """Parse a curation file into the closed models the manifest can hold."""
    source = Path(path)
    try:
        document = tomllib.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CurationRefused("curation_file_unreadable", f"{source}: {exc}") from exc
    for table, fields in _NULLABLE.items():
        values = document.get(table)
        if not isinstance(values, dict):
            continue
        for field in fields:
            if values.get(field) == "":
                values[field] = None
    try:
        return CurationFile.model_validate(document)
    except ValidationError as exc:
        raise CurationRefused("curation_file_invalid", _validation_detail(exc)) from exc


@dataclass(frozen=True, slots=True)
class CurationMetrics:
    """What one curation pass moved, and how much the sharing was worth.

    `object_count` and `unique_bytes` count the distinct file contents found by
    the walk. Layer manifests and validation evidence are derived objects that
    the envelope also stores; they are excluded here because the number this
    exists to report is the corpus dedup ratio, and mixing derived objects into
    it makes a 14.3x collapse read as something else.

    `unique_bytes` is therefore a floor on disk use rather than a measurement of
    it. It also excludes the one extra copy each digest needs for every mode
    beyond 0644 (see `_ObjectStore._materialise`), so `dedup_ratio` slightly
    overstates the saving wherever an executable shares its bytes with a plain
    file.
    """

    file_count: int
    object_count: int
    logical_bytes: int
    unique_bytes: int
    dedup_ratio: float
    largest_file_bytes: int
    walk_seconds: float


@dataclass(frozen=True, slots=True)
class CuratedEnvelope:
    root: Path
    manifest: HarborDatasetManifestV1
    manifest_digest: str
    #: Layer entries per `bundle_path`, in the order the manifest's layer object
    #: encodes them. Kept so a caller can compare against the tree without
    #: reading every byte back off disk a second time.
    entries: Mapping[str, tuple[LayerEntry, ...]]
    metrics: CurationMetrics


@dataclass(slots=True)
class _Counters:
    entries: int = 0
    files: int = 0
    logical_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _Member:
    name: str
    declared_digest: str | None


def _object_path(root: Path, digest: str) -> Path:
    hexdigest = digest.removeprefix("sha256:")
    return root / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest


def _make_directory(root: Path, target: Path) -> None:
    """Create `target` under `root` at the envelope's fixed directory mode.

    `Path.mkdir(mode=...)` is masked by the process umask, and with
    `parents=True` the parents do not receive the requested mode at all -- so
    under `umask 077` the envelope root and every `objects/sha256/aa/bb` level
    come out 0700 while the task trees come out 0755. Each level is chmod'ed
    on the way back up, which is what makes the emitted tree a property of the
    curator rather than of the shell that ran it.
    """
    target.mkdir(parents=True, exist_ok=True)
    current = target
    while True:
        current.chmod(_DIR_MODE)
        if current == root:
            return
        current = current.parent


def _hash_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            hasher.update(chunk)
            size += len(chunk)
    return f"sha256:{hasher.hexdigest()}", size


def _verify_object(target: Path, digest: str, size: int) -> None:
    """Read a stored object back before agreeing it is the one we wanted."""
    actual_digest, actual_size = _hash_file(target)
    if actual_digest != digest or actual_size != size:
        raise CurationRefused(
            "object_corrupt",
            f"{target.name} holds {actual_digest} of {actual_size} bytes",
        )


@contextmanager
def _refusals(detail: str) -> Iterator[None]:
    """Speak the importer's refusal codes in the curator's own exception."""
    try:
        yield
    except _Refusal as exc:
        raise CurationRefused(exc.code, detail) from exc


def write_object(root: Path, data: bytes) -> str:
    """Store `data` in the envelope's CAS and return its digest.

    The two-level `aa/bb/<hex>` fanout under `objects/sha256` is the layout
    `LocalManifestReader` resolves against, so it is a format constant and not
    a directory-sharding preference.

    An object that is already there is verified and left alone. That path is
    reached within a single run -- two members with identical trees encode the
    same layer manifest, and identical evidence digests the same -- and by a
    second dataset curated into a store this one shares. It is not a whole-run
    replay: `curate_dataset` refuses `envelope_occupied` rather than write over
    a task tree it did not create. "Assume whatever is there is right" is how a
    truncated object survives, so the stored bytes are read back before the skip.
    """
    digest = digest_bytes(data)
    target = _object_path(root, digest)
    if target.exists():
        _verify_object(target, digest, len(data))
        return digest
    _make_directory(root, target.parent)
    staging = target.with_name(f".{target.name}.incoming")
    staging.write_bytes(data)
    os.replace(staging, target)
    target.chmod(REGULAR_MODE)
    return digest


def write_manifest(root: Path, document: dict[str, Any]) -> str:
    """Serialise `document` canonically to the envelope root and digest it.

    RFC 8785 plus exactly one trailing newline: the manifest digest a
    publication pins is taken over these bytes, so a formatter that reflows
    the JSON or drops the LF changes every downstream receipt.
    """
    raw = rfc8785.dumps(document) + b"\n"
    (root / MANIFEST_NAME).write_bytes(raw)
    return digest_bytes(raw)


class _ObjectStore:
    """Digest-keyed object store whose objects are also the envelope's files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.blobs: dict[str, int] = {}
        self.records: dict[str, ObjectRecord] = {}
        self.largest = 0
        self._staging = root / _STAGING
        _make_directory(root, self._staging)
        self._sequence = 0
        #: `(digest, mode)` -> an existing file to hardlink from. One inode
        #: carries one mode, so identical bytes at two modes need two inodes.
        self._links: dict[tuple[str, int], Path] = {}

    def record(
        self, digest: str, size: int, kind: _ObjectKind, content_type: str | None
    ) -> None:
        """Register one object in the manifest inventory, exactly once.

        A digest is one object, so the same digest arriving under two kinds is
        a curator bug rather than a collision worth resolving quietly.
        """
        existing = self.records.get(digest)
        if existing is not None:
            if existing.kind != kind or existing.size_bytes != size:
                raise CurationRefused("object_kind_conflict", digest)
            return
        self.records[digest] = ObjectRecord(
            digest=digest, size_bytes=size, content_type=content_type, kind=kind
        )

    def absorb(
        self,
        parent_fd: int,
        name: str,
        target: Path,
        relative: str,
        display: str,
        path_stat: os.stat_result,
        task: _Counters,
        job: _Counters,
        limits: ImportLimits,
    ) -> LayerEntry:
        """Hash one source file once, store it if new, and link it into place."""
        task.files += 1
        job.files += 1
        if (
            task.files > limits.max_files_per_task
            or job.files > limits.max_files_per_job
            or path_stat.st_size > limits.max_file_bytes
        ):
            raise CurationRefused("resource_limit", display)
        mode = (
            EXECUTABLE_MODE if stat.S_IMODE(path_stat.st_mode) & 0o111 else REGULAR_MODE
        )
        digest, size, staging = self._stage(parent_fd, name, display, path_stat, limits)
        task.logical_bytes += size
        job.logical_bytes += size
        if (
            task.logical_bytes > limits.max_task_bytes
            or job.logical_bytes > limits.max_job_bytes
        ):
            staging.unlink(missing_ok=True)
            raise CurationRefused("resource_limit", display)
        self.largest = max(self.largest, size)
        self._place(digest, size, staging)
        self._materialise(digest, mode, target, display)
        return LayerEntry(path=relative, digest=digest, size=size, mode=mode)

    def discard(self, tree: Path) -> None:
        """Drop an emitted task tree and every link source inside it.

        Called when a member turns out to be unconvertible after its bytes are
        already on disk. Removing the tree is the obvious half. The other half
        is `_links`: a `(digest, mode)` entry pointing into the removed tree is
        a hardlink source that no longer exists, and the next member with the
        same content at the same mode would fail `os.link` with ENOENT and be
        reported as `link_failed` -- a curator bug wearing a filesystem error's
        clothing, and one that only appears when a failed member happens to
        precede a good one.

        The CAS objects themselves stay: they are content-addressed and may
        already be shared with a member that converted. `prune` sweeps the ones
        that end up referenced by nothing.
        """
        shutil.rmtree(tree, ignore_errors=True)
        for key, source in list(self._links.items()):
            if source.is_relative_to(tree):
                del self._links[key]

    def prune(self, referenced: set[str]) -> None:
        """Forget, and unlink, every object the emitted manifest does not name.

        A failed member's blobs are the only things that reach here. Leaving
        them listed is not cosmetic: `HarborDatasetImporter` reads every record
        in `manifest.objects`, and snapshots each one that no task or component
        tree covers as a standalone object -- so an unreferenced blob is bytes
        that get validated, counted against the job's limits, and published.
        """
        for digest in list(self.records):
            if digest in referenced:
                continue
            del self.records[digest]
            if self.blobs.pop(digest, None) is not None:
                _object_path(self.root, digest).unlink(missing_ok=True)
        # `largest_file_bytes` is a claim about the envelope, not about the
        # walk, so a file that only a failed member had cannot go on holding
        # the record. Every blob's size is its source file's size, so the
        # surviving blobs are the answer.
        self.largest = max(self.blobs.values(), default=0)

    def close(self, *, strict: bool) -> None:
        """Remove the staging directory, which is empty unless a file leaked.

        `strict` is the difference between the two callers, and it matters.
        On a clean run a surviving staged file must fail the curation: the
        manifest is about to be written and its digest would certify an
        envelope carrying a file nothing declares. While an exception is
        unwinding, the refusal already in flight is the more useful error, so
        the removal is best effort and the directory is left as the evidence.
        """
        try:
            self._staging.rmdir()
            return
        except OSError as exc:
            if not strict:
                return
            failure = exc
        leaked: list[str] = []
        with contextlib.suppress(OSError):
            leaked = sorted(item.name for item in self._staging.iterdir())
        raise CurationRefused(
            "staging_leaked", f"{self._staging} survived curation holding {leaked}"
        ) from failure

    def _stage(
        self,
        parent_fd: int,
        name: str,
        display: str,
        path_stat: os.stat_result,
        limits: ImportLimits,
    ) -> tuple[str, int, Path]:
        """Stream the source into staging while hashing it. One read, ever.

        The digest is not known until the last byte, so the bytes have to land
        somewhere before the store can decide whether it already has them.
        Staging and the object store share a directory tree, so promoting is a
        rename rather than a second copy.

        Hashing twice would be the obvious way to detect a source that changes
        mid-curation, and it is the wrong way: it doubles a 169.50 GB read over
        SMB. The stat identity check `LocalManifestReader` uses for exactly this
        is cheap and catches the same thing.
        """
        staging = self._staging / f"incoming-{self._sequence}"
        self._sequence += 1
        try:
            source = os.open(
                name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=parent_fd
            )
        except OSError as exc:
            raise CurationRefused("path_forbidden", display) from exc
        try:
            destination = os.open(
                staging,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                REGULAR_MODE,
            )
        except OSError as exc:
            os.close(source)
            raise CurationRefused("staging_unavailable", str(staging)) from exc
        hasher = hashlib.sha256()
        copied = 0
        started = time.monotonic()
        try:
            before = os.fstat(source)
            if not stat.S_ISREG(before.st_mode) or not _same_stat(before, path_stat):
                raise CurationRefused("member_replaced", display)
            while True:
                if time.monotonic() - started > limits.file_timeout_seconds:
                    raise CurationRefused("resource_limit", display)
                chunk = os.read(source, _CHUNK)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > limits.max_file_bytes:
                    raise CurationRefused("resource_limit", display)
                hasher.update(chunk)
                _write_all(destination, chunk)
            after = os.fstat(source)
            after_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (
                copied != before.st_size
                or not _same_stat(before, after)
                or not _same_stat(before, after_path)
            ):
                raise CurationRefused("member_replaced", display)
        except BaseException:
            staging.unlink(missing_ok=True)
            raise
        finally:
            os.close(source)
            os.close(destination)
        return f"sha256:{hasher.hexdigest()}", copied, staging

    def _place(self, digest: str, size: int, staging: Path) -> None:
        target = _object_path(self.root, digest)
        if digest in self.blobs:
            staging.unlink()
            return
        if target.exists():
            _verify_object(target, digest, size)
            staging.unlink()
        else:
            _make_directory(self.root, target.parent)
            os.replace(staging, target)
            target.chmod(REGULAR_MODE)
        self.blobs[digest] = size
        self._links[(digest, REGULAR_MODE)] = target
        self.record(digest, size, "blob", None)

    def _materialise(self, digest: str, mode: int, target: Path, display: str) -> None:
        source = self._links.get((digest, mode))
        if source is None:
            # First file of this content at this mode. The stored object is
            # 0644 by construction, and chmod would follow the link into the
            # object and rewrite every other file sharing it, so this one gets
            # its own inode and becomes the link source for the rest.
            shutil.copyfile(_object_path(self.root, digest), target)
            target.chmod(mode)
            self._links[(digest, mode)] = target
            return
        try:
            os.link(source, target)
        except OSError as exc:
            # `os.link` across filesystems fails with EXDEV. The envelope root
            # and its object store are one directory tree by construction, so
            # this cannot happen -- and if someone later splits them, the
            # failure mode without this is a silent 169.50 GB copy.
            raise CurationRefused(
                "link_failed", f"{source} -> {target}: {exc.strerror} ({display})"
            ) from exc


def _dataset_record(raw: bytes) -> tuple[DatasetRecord, tuple[_Member, ...]]:
    """Read `tasks/dataset.toml` for the dataset's identity and member order.

    The source revision is the digest of these bytes. Every member's own
    content digest is declared inside them, so pinning the descriptor pins the
    whole corpus without the curator inventing a revision nobody stated.
    """
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise CurationRefused("dataset_toml_invalid", str(exc)) from exc
    table = document.get("dataset")
    members = document.get("tasks")
    if not isinstance(table, dict) or not isinstance(members, list):
        raise CurationRefused(
            "dataset_toml_invalid", "dataset.toml needs [dataset] and [[tasks]]"
        )
    parsed: list[_Member] = []
    for member in members:
        name = member.get("name") if isinstance(member, dict) else None
        digest = member.get("digest") if isinstance(member, dict) else None
        if not isinstance(name, str) or "/" not in name:
            raise CurationRefused(
                "dataset_toml_invalid", f"member name is not 'org/name': {name!r}"
            )
        parsed.append(
            _Member(
                name=name, declared_digest=digest if isinstance(digest, str) else None
            )
        )
    try:
        record = DatasetRecord(
            name=table.get("name", ""),
            version=table.get("version", ""),
            description=table.get("description"),
            source_revision=SourceRevision(
                kind="sha256", value=hashlib.sha256(raw).hexdigest()
            ),
        )
    except ValidationError as exc:
        raise CurationRefused("dataset_toml_invalid", str(exc)) from exc
    return record, tuple(parsed)


def _absent(root_fd: int, relative: str) -> bool:
    """Whether `relative` is simply not there, as opposed to unreadable.

    The reader answers `path_forbidden` to a missing file and to an
    unreadable one alike, and the difference decides whether a check may be
    skipped. Only ENOENT is silence; everything else is a corpus somebody
    needs to look at.
    """
    try:
        os.stat(relative, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


@dataclass(frozen=True, slots=True)
class _Declaration:
    """One `[[environment.mcp_servers]]` entry, and where it was declared.

    The four fields the corpus carries plus the image that holds the server,
    which is the task's and not the entry's. `first_task` exists because
    "calendar_server is uncurated" is not actionable on its own -- an operator
    needs one task to open.
    """

    transport: Literal["stdio", "sse", "streamable-http"]
    command: str | None
    args: tuple[str, ...]
    url: str | None
    image_ref: str | None
    first_task: str

    @property
    def runtime(self) -> tuple[Any, ...]:
        return (self.transport, self.command, self.args, self.url, self.image_ref)


def _transport(raw: object, display: str) -> Literal["stdio", "sse", "streamable-http"]:
    """One of V1's three transports, or a refusal naming what was declared.

    Not defaulted when absent. All 4,376 APEX declarations say `stdio`, and a
    curator that filled it in for a corpus that did not would be guessing at
    the one field that decides whether `command` or `url` is the endpoint.
    """
    if raw == "stdio":
        return "stdio"
    if raw == "sse":
        return "sse"
    if raw == "streamable-http":
        return "streamable-http"
    raise CurationRefused("unsupported_app_definition", f"{display}: transport {raw!r}")


def _declared_servers(
    reader: LocalManifestReader,
    root_fd: int,
    members: Sequence[_Member],
    limits: ImportLimits,
) -> tuple[dict[str, _Declaration], dict[str, tuple[str, ...]]]:
    """Every MCP server the corpus declares, and which task declares which.

    Read before the walk, deliberately. The 4,376 declarations across 480
    `task.toml` files are a few megabytes; the trees beside them are 169.50 GB.
    An app nobody curated is the same refusal either way, and finding out first
    is the difference between a second and two hours of SMB reads.

    A name declared twice with two different runtimes is refused rather than
    resolved. V1 gives an app one definition, so a curator that picked the
    first would publish one task's command as every task's, silently.
    """
    declared: dict[str, _Declaration] = {}
    per_task: dict[str, tuple[str, ...]] = {}
    for member in members:
        source_task_id = member.name.rsplit("/", 1)[-1]
        path = PurePosixPath(f"tasks/{source_task_id}/task.toml")
        display = path.as_posix()
        with _refusals(display):
            raw = reader.read_manifest(root_fd, path, limits)
        try:
            document = tomllib.loads(raw.decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise CurationRefused(
                "unsupported_source_shape", f"{display}: {exc}"
            ) from exc
        environment = document.get("environment")
        environment = environment if isinstance(environment, dict) else {}
        image = environment.get("docker_image")
        servers = environment.get("mcp_servers")
        names: list[str] = []
        for server in servers if isinstance(servers, list) else []:
            name = server.get("name") if isinstance(server, dict) else None
            if not isinstance(name, str) or not name:
                raise CurationRefused(
                    "unsupported_source_shape",
                    f"{display}: an [[environment.mcp_servers]] entry has no name",
                )
            args = server.get("args")
            entry = _Declaration(
                transport=_transport(server.get("transport"), f"{display}: {name}"),
                command=server.get("command"),
                args=tuple(str(item) for item in args)
                if isinstance(args, list)
                else (),
                url=server.get("url"),
                image_ref=image if isinstance(image, str) else None,
                first_task=source_task_id,
            )
            existing = declared.setdefault(name, entry)
            if existing.runtime != entry.runtime:
                raise CurationRefused(
                    "app_declaration_conflict",
                    f"{name} is declared differently by {existing.first_task} "
                    f"and {source_task_id}",
                )
            names.append(name)
        per_task[source_task_id] = tuple(sorted(set(names)))
    return declared, per_task


def _shim_stateful(
    reader: LocalManifestReader, root_fd: int, limits: ImportLimits
) -> frozenset[str]:
    """The servers `environment/runtime/apex-mcp` says keep state.

    One direction, on purpose. An arm exporting `STATE_LOCATION` or
    `HAS_STATE` is the corpus stating that server keeps state; an arm that
    mentions neither states nothing, and reading that absence as "not
    stateful" let the corpus override a human toward the *laxer* value --
    toward exemption from the dump contract that statefulness exists to
    trigger. It bites in the real corpus: `mail_server` gets
    `APP_MAIL_DATA_ROOT=/.apps_data/mail` and `calendar_server` gets
    `APP_CALENDAR_DATA_ROOT=/.apps_data/calendar`, both under the same
    `/.apps_data` the three `STATE_LOCATION` servers use.

    A dataset without the shim yields an empty set and no cross-check. A shim
    that exists and cannot be read is a refusal: a check that can no-op
    without complaining is a check that will eventually stop running.
    """
    try:
        raw = reader.read_manifest(root_fd, STATE_SHIM, limits)
    except _Refusal as exc:
        if _absent(root_fd, STATE_SHIM.as_posix()):
            return frozenset()
        raise CurationRefused(
            "app_state_unreadable", f"{STATE_SHIM.as_posix()}: {exc.code}"
        ) from exc
    text = raw.decode("utf-8", errors="replace")
    return frozenset(
        match.group("name")
        for match in _SHIM_ARM.finditer(text)
        if "STATE_LOCATION" in match.group("body") or "HAS_STATE" in match.group("body")
    )


def _check_component(
    reader: LocalManifestReader,
    root_fd: int,
    name: str,
    app: CuratedApp,
    limits: ImportLimits,
) -> None:
    """Verify the human's server-to-source-tree mapping against the tree.

    Ten of the eleven APEX trees hold exactly one `mcp_servers/<name>`, so the
    mapping looks derivable -- and `environment/mcps/fmp` holds `fmp_server`
    *and* an undeclared `auth_server`, so deriving it means picking one of two
    at random for the app that carries the API key. A human states it and the
    machine checks it, which is the only arrangement where the ambiguous case
    is safe.

    Missing and unreadable get different codes. Diagnosing a permission or
    path-length refusal as "the directory is not there" sends an operator to
    fix a mapping that was right all along.
    """
    relative = f"{app.component_path}/mcp_servers/{name}"
    try:
        parts = _relative_parts(relative, limits)
    except _Refusal as exc:
        raise CurationRefused(
            "app_component_unreadable", f"{name}: {exc.code}"
        ) from exc
    try:
        # `_open_directory` is private to the importer and has no public
        # counterpart: `snapshot_tree` copies, and every other entry point
        # wants a file. It is imported the same way the rest of this module's
        # importer privates are -- one algorithm, one copy.
        os.close(reader._open_directory(root_fd, parts))
    except _Refusal as exc:
        if _absent(root_fd, relative):
            raise CurationRefused(
                "app_component_missing",
                f"{name}: {app.component_path} holds no mcp_servers/{name}",
            ) from exc
        raise CurationRefused(
            "app_component_unreadable", f"{name}: {relative} ({exc.code})"
        ) from exc


def _check_apps(
    reader: LocalManifestReader,
    root_fd: int,
    curation: CurationFile,
    declared: Mapping[str, _Declaration],
    limits: ImportLimits,
) -> None:
    """Refuse, rather than synthesize, for every server the corpus declares.

    Five gates, and each one exists because the alternative is a fiction: an
    app with no entry cannot be completed from anything on disk; an entry with
    a gap would produce an `AppDefinition` M3's completeness gate refuses one
    milestone later with a worse diagnostic; an entry whose stated mapping
    does not exist points at the wrong tree; two apps sharing an identity are
    one component path with two owners; and an entry declaring itself
    stateless where the corpus says otherwise exempts itself from the dump
    contract.

    Apps curated but never declared are ignored on purpose. A curation file
    that covers more than one dataset is an ordinary thing to want, and an
    unused entry harms nothing.
    """
    stateful = _shim_stateful(reader, root_fd, limits)
    owners: dict[str, str] = {}
    for name in sorted(declared):
        app = curation.apps.get(name)
        if app is None:
            raise CurationRefused(
                "app_uncurated",
                f"{name} is declared by task {declared[name].first_task} "
                f"and has no entry in the curation file",
            )
        gap = curation_gap(app)
        if gap is not None:
            raise CurationRefused("app_incomplete", f"{name}.{gap.field}: {gap.reason}")
        _check_component(reader, root_fd, name, app, limits)
        for key in (app.identity, app.slug):
            owner = owners.setdefault(key, name)
            if owner != name:
                raise CurationRefused(
                    "app_identity_collision", f"{owner} and {name} both claim {key!r}"
                )
        if name in stateful and not app.is_stateful:
            raise CurationRefused(
                "app_state_contradicted",
                f"{name}: curation declares is_stateful = false, "
                f"{STATE_SHIM.as_posix()} gives it a state location",
            )


def _walk(
    store: _ObjectStore,
    source_fd: int,
    target: Path,
    bundle_path: str,
    prefix: str,
    entries: list[LayerEntry],
    task: _Counters,
    job: _Counters,
    limits: ImportLimits,
) -> None:
    """Descriptor-relative, no-follow walk of one strict Harbor task tree.

    Deliberately the same shape as `LocalManifestReader._copy_directory`: names
    are collected, sorted, and stat'ed without following, directories carry no
    metadata, and anything that is neither a directory nor a regular file is a
    refusal. The reader would refuse those later anyway; finding out before
    169.50 GB has been read is the cheaper half of the same rule.
    """
    names: list[str] = []
    with os.scandir(source_fd) as scanner:
        for item in scanner:
            task.entries += 1
            job.entries += 1
            if (
                task.entries > limits.max_entries_per_task
                or job.entries > limits.max_entries_per_job
            ):
                raise CurationRefused("resource_limit", bundle_path)
            names.append(item.name)
    for name in sorted(names):
        relative = f"{prefix}/{name}" if prefix else name
        display = f"{bundle_path}/{relative}"
        with _refusals(display):
            _relative_parts(relative, limits)
        try:
            path_stat = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        except OSError as exc:
            raise CurationRefused("member_replaced", display) from exc
        if stat.S_ISDIR(path_stat.st_mode):
            child = target / name
            child.mkdir(mode=_DIR_MODE)
            child.chmod(_DIR_MODE)
            entries.append(LayerEntry(path=relative, directory=True))
            try:
                child_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=source_fd,
                )
            except OSError as exc:
                raise CurationRefused("path_forbidden", display) from exc
            try:
                _walk(
                    store,
                    child_fd,
                    child,
                    bundle_path,
                    relative,
                    entries,
                    task,
                    job,
                    limits,
                )
                # The same post-recursion identity check `_copy_directory`
                # makes. The open descriptor pins the inode we actually read,
                # so the emitted tree is sound either way -- but a directory
                # whose name was swapped underneath the walk means the source
                # moved during curation, and the tree we are describing is no
                # longer the tree anyone else will find at that path.
                after = os.fstat(child_fd)
                after_path = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
                if not _same_stat(path_stat, after) or not _same_stat(
                    path_stat, after_path
                ):
                    raise CurationRefused("member_replaced", display)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(path_stat.st_mode):
            entries.append(
                store.absorb(
                    source_fd,
                    name,
                    target / name,
                    relative,
                    display,
                    path_stat,
                    task,
                    job,
                    limits,
                )
            )
        else:
            raise CurationRefused("path_forbidden", display)


def _evidence(
    source_task_id: str,
    bundle_digest: str,
    declared_digest: str | None,
    checks: Sequence[str],
) -> bytes:
    """What the curator actually checked, said in the bytes it digests.

    `ValidationRecord.status` has one value, so the record alone cannot
    distinguish a tree somebody verified from a tree somebody asserted. The
    evidence object is where the difference is written down -- including the
    digest `tasks/dataset.toml` declared, which is the corpus's own claim about
    the member and is not always the tree's.
    """
    return (
        rfc8785.dumps(
            {
                "bundle_digest": bundle_digest,
                "checks": sorted(checks),
                "declared_digest": declared_digest,
                "source_task_id": source_task_id,
                "status": "passed",
                "validator": CURATOR_NAME,
                "validator_version": CURATOR_VERSION,
            }
        )
        + b"\n"
    )


def _diagnostic(source_task_id: str, failure: _Unconvertible) -> bytes:
    """What was wrong with one member, in the bytes the failure record digests.

    `ConversionFailure` carries a category from a thirteen-value list and a
    digest. The category alone cannot tell an operator which file was missing
    or what the tree claimed to be called, and the closed list is closed on
    purpose -- so the sentence goes here, content-addressed and uploaded with
    the envelope, and the manifest points at it. Canonical JSON with no clock
    in it, for the same reason the manifest has none: the same corpus curated
    twice has to produce the same digest.
    """
    return (
        rfc8785.dumps(
            {
                "category": failure.category,
                "converter": CURATOR_NAME,
                "converter_version": CURATOR_VERSION,
                "detail": failure.detail,
                "source_task_id": source_task_id,
            }
        )
        + b"\n"
    )


def _record_failure(
    store: _ObjectStore, out_root: Path, member: _Member, failure: _Unconvertible
) -> ConversionFailure:
    """Turn one unconvertible member into the manifest's record of it."""
    source_task_id = member.name.rsplit("/", 1)[-1]
    store.discard(out_root / f"tasks/{source_task_id}")
    diagnostic = _diagnostic(source_task_id, failure)
    digest = write_object(out_root, diagnostic)
    store.record(digest, len(diagnostic), "diagnostic", "application/json")
    return ConversionFailure(
        source_task_id=source_task_id,
        category=failure.category,
        diagnostic_digest=digest,
    )


def _curate_task(
    reader: LocalManifestReader,
    root_fd: int,
    store: _ObjectStore,
    out_root: Path,
    ordinal: int,
    member: _Member,
    app_identities: Sequence[str],
    job: _Counters,
    limits: ImportLimits,
) -> tuple[TaskRecord, tuple[LayerEntry, ...]]:
    source_task_id = member.name.rsplit("/", 1)[-1]
    bundle_path = f"tasks/{source_task_id}"
    with _refusals(bundle_path):
        _relative_parts(bundle_path, limits)
    if member.declared_digest is not None and not _DECLARED_DIGEST.match(
        member.declared_digest
    ):
        # Cheapest check there is, and the only member failure that can be
        # decided before a byte of the tree is read. A declaration that is not
        # a digest cannot agree with any tree, now or after a re-pack.
        raise _Unconvertible(
            "identity_collision_or_unstable_digest",
            f"dataset.toml declares {member.declared_digest!r}, "
            "which is not a sha256:<64 hex> digest",
        )
    target = out_root / bundle_path
    if target.exists():
        raise CurationRefused("envelope_occupied", bundle_path)
    target.mkdir(parents=True)
    target.chmod(_DIR_MODE)
    entries: list[LayerEntry] = []
    task = _Counters()
    with _refusals(bundle_path):
        source_fd = reader._open_directory(root_fd, ("tasks", source_task_id))
    try:
        _walk(store, source_fd, target, bundle_path, "", entries, task, job, limits)
    finally:
        os.close(source_fd)

    # Everything from here to `evidence_digest` is a *check*, and every write it
    # would otherwise interleave is deferred past them. A member that fails a
    # check is discarded, and an object written before the failure would be an
    # object the manifest never names -- garbage the importer would still read,
    # validate, and publish as a loose blob.
    try:
        layer_bytes = encode_layer_manifest(entries)
    except LayerManifestError as exc:
        # The encoder enforces invariants the walk cannot see from one entry at
        # a time -- a path nested below a file, a duplicate. Reaching M1 with
        # one of those is the same refusal, one upload later.
        raise _Unconvertible("unsupported_source_shape", str(exc)) from exc

    bundle_digest = harbor_content_digest(target)
    checks = ["layer_manifest_encoded", "no_symlink_or_special_entry"]
    if member.declared_digest is not None:
        # The declared digest is recorded, not enforced. Measured against the
        # real `apex-agents` mount on 2026-08-25, every sampled member's
        # `tasks/dataset.toml` digest disagrees with `harbor_content_digest` of
        # the tree beside it -- the worlds are unpacked into `environment/`
        # after `harbor add` wrote those digests, so they describe a tree state
        # that no longer exists. Refusing on the mismatch would refuse all 480
        # members over stale metadata; publishing the declared value instead of
        # the computed one would hand M1 a digest it re-derives and rejects.
        # So the tree is the truth, and the disagreement travels with the
        # envelope as evidence somebody can audit.
        checks.append(
            "declared_digest_matches_tree"
            if member.declared_digest == bundle_digest
            else "declared_digest_stale"
        )
    try:
        metadata = parse_bundle(target)
    except BundleError as exc:
        raise _Unconvertible("unsupported_source_shape", str(exc)) from exc
    if metadata.qualified_name != member.name:
        raise _Unconvertible(
            "identity_collision_or_unstable_digest",
            f"the tree names {metadata.qualified_name}, "
            f"dataset.toml says {member.name}",
        )
    if not metadata.schema_valid:
        # `parse_bundle` is deliberately tolerant past `[task] name` -- it
        # reports a missing required file rather than raising -- so the curator
        # has to read `schema_errors` to notice. `REQUIRED_FILES` is
        # `task.toml` and `instruction.md`, which is exactly what V1 calls
        # `missing_instruction_or_criteria`.
        raise _Unconvertible(
            "missing_instruction_or_criteria", "; ".join(metadata.schema_errors)
        )
    checks.append("harbor_bundle_parsed")

    topology: TopologyRecord = _topology(target)
    if topology.environment_type == "non_docker" and not (target / "tests").is_dir():
        # Both halves, deliberately. A non-Docker task is an ordinary Harbor
        # task and a Docker task with no `tests/` is graded some other way;
        # only a member that names neither an image nor anything to run has
        # nothing an execution engine could do with it.
        raise _Unconvertible(
            "missing_image_or_verifier",
            "no docker image, no environment/Dockerfile, and no tests/ directory",
        )

    evidence = _evidence(source_task_id, bundle_digest, member.declared_digest, checks)
    layer_digest = write_object(out_root, layer_bytes)
    store.record(layer_digest, len(layer_bytes), "layered_manifest", CONTENT_TYPE)
    evidence_digest = write_object(out_root, evidence)
    store.record(evidence_digest, len(evidence), "evidence", "application/json")
    try:
        record = TaskRecord(
            ordinal=ordinal,
            source_task_id=source_task_id,
            harbor_name=member.name,
            bundle_path=bundle_path,
            bundle_digest=bundle_digest,
            bundle_manifest_digest=layer_digest,
            resources=TaskResources(**tree_resources(entries)),
            conversion=ConversionRecord(status="converted", source_record_digest=None),
            validation=ValidationRecord(
                status="passed",
                validator=CURATOR_NAME,
                validator_version=CURATOR_VERSION,
                evidence_digest=evidence_digest,
            ),
            topology=topology,
            app_identities=list(app_identities),
        )
    except ValidationError as exc:
        raise CurationRefused("task_record_invalid", f"{bundle_path}: {exc}") from exc
    return record, tuple(entries)


def _curate_app(
    reader: LocalManifestReader,
    root_fd: int,
    store: _ObjectStore,
    out_root: Path,
    name: str,
    app: CuratedApp,
    declaration: _Declaration,
    job: _Counters,
    limits: ImportLimits,
) -> tuple[AppRecord, tuple[LayerEntry, ...]]:
    """Walk one app's component tree into the envelope and record it.

    The component travels the same way a task tree does -- one walk, one hash
    per file, hardlinked out of the shared object store -- because the eleven
    APEX trees share their `packages/` vendor directories and a copying
    implementation would store each one eleven times.

    `AppComponent.digest` is `directory_digest`, not `harbor_content_digest`.
    They share a rule and differ in scope: the latter knows `task.toml` and
    `environment/`, and a component tree is not a bundle. M1 re-derives the
    former in `_validate_component_snapshot`, so this is a format constant.
    """
    component_path = f"components/{app.slug}"
    with _refusals(component_path):
        _relative_parts(component_path, limits)
    target = out_root / component_path
    if target.exists():
        raise CurationRefused("envelope_occupied", component_path)
    _make_directory(out_root, target)
    entries: list[LayerEntry] = []
    counters = _Counters()
    with _refusals(app.component_path):
        source_fd = reader._open_directory(
            root_fd, _relative_parts(app.component_path, limits)
        )
    try:
        _walk(
            store, source_fd, target, component_path, "", entries, counters, job, limits
        )
    finally:
        os.close(source_fd)

    try:
        layer_bytes = encode_layer_manifest(entries)
    except LayerManifestError as exc:
        raise CurationRefused(
            "layer_manifest_invalid", f"{component_path}: {exc}"
        ) from exc
    tree_digest = directory_digest(target)
    if app.source_tree_digest and app.source_tree_digest != tree_digest:
        # A pinned digest is a receipt, and a receipt that disagrees with the
        # goods is the whole reason to write one down. For a vendored app it is
        # also the only identity there is: no upstream commit exists to check
        # instead.
        raise CurationRefused(
            "app_tree_digest_mismatch",
            f"{name}: curation pins {app.source_tree_digest}, "
            f"{app.component_path} digests to {tree_digest}",
        )
    layer_digest = write_object(out_root, layer_bytes)
    store.record(layer_digest, len(layer_bytes), "layered_manifest", CONTENT_TYPE)
    try:
        record = AppRecord(
            identity=app.identity,
            slug=app.slug,
            version=app.version,
            component=AppComponent(
                path=component_path,
                digest=tree_digest,
                layer_manifest_digest=layer_digest,
                resources=TaskResources(**tree_resources(entries)),
                kind="catalog_app",
            ),
            definition=AppDefinition(
                name=name,
                description=app.description,
                source_repo_url=app.source_repo_url,
                # Only a vendored app reaches the fallback: `curation_gap`
                # refuses a user-published one that states no commit.
                source_commit=app.source_commit or VENDORED_SOURCE_COMMIT,
                license_expression=app.license_expression,
                transport=declaration.transport,
                command=declaration.command,
                args=list(declaration.args),
                url=declaration.url,
                image_ref=declaration.image_ref,
                install_lines=list(app.install_lines or ()),
                tools=[
                    AppTool(
                        name=tool.name,
                        description=tool.description,
                        is_destructive=tool.is_destructive,
                    )
                    for tool in sorted(app.tools or (), key=lambda item: item.name)
                ],
                credentials=[
                    AppCredential(
                        env_var=credential.env_var,
                        description=credential.description,
                        required=credential.required,
                        third_party_api=credential.third_party_api,
                    )
                    for credential in sorted(
                        app.credentials or (), key=lambda item: item.env_var
                    )
                ],
                is_stateful=app.is_stateful,
                seed_data_digest=app.seed_data_digest,
                state_dump_command=app.state_dump_command or None,
                state_dump_path=app.state_dump_path or None,
            ),
        )
    except ValidationError as exc:
        raise CurationRefused(
            "unsupported_app_definition", f"{name}: {_validation_detail(exc)}"
        ) from exc
    return record, tuple(entries)


def curate_dataset(
    source_root: Path | str,
    curation: CurationFile,
    out_root: Path | str,
    *,
    limits: ImportLimits | None = None,
    limit: int | None = None,
) -> CuratedEnvelope:
    """Turn a strict Harbor dataset tree into a V1 canonical envelope.

    The order is fixed and each step is observable: read `tasks/dataset.toml`
    for the ordinal order, walk each member's tree once descriptor-relative and
    no-follow, hash every regular file once and store it under its digest, link
    it into the envelope, then emit the layer manifest, the validation evidence,
    and the canonical manifest over the whole thing.

    The emitted manifest is validated against the importer's own schema and
    invariant checks before it is written, so a curation run that produces
    something M1 would refuse fails here, with the source tree still in hand.

    `limit` takes the first N members in the descriptor's own order, which is
    what makes a frozen sample reproducible: `--limit 5` twice is the same five
    members with the same manifest digest on any machine. Everything else --
    the dataset's source revision, the curation file's mapping digest -- still
    describes the whole corpus, because that is what was declared.

    The whole run is deterministic by construction, and the parts that make it
    so are each load-bearing: `objects` and `conversion_failures` are sorted,
    `tasks` keeps the descriptor's ordinal order, and no wall clock reaches the
    emitted document. `walk_seconds` is a metric, never a manifest field.
    """
    limits = limits or ImportLimits()
    started = time.monotonic()
    source = Path(source_root)
    root = Path(out_root)
    _make_directory(root, root)

    reader = LocalManifestReader()
    store = _ObjectStore(root)
    job = _Counters()
    with _refusals(str(source)):
        root_fd = reader.open_root(source)
    try:
        try:
            with _refusals(DATASET_TOML.as_posix()):
                raw = reader.read_manifest(root_fd, DATASET_TOML, limits)
            dataset, members = _dataset_record(raw)
            if limit is not None:
                if limit < 1:
                    raise CurationRefused("limit_invalid", f"--limit {limit}")
                members = members[:limit]
            if len(members) > limits.max_tasks:
                # The one limit the importer can only reach after the walk. The
                # member count is known from the descriptor, so refusing here costs
                # nothing and saves reading a corpus that was never going to import.
                raise CurationRefused(
                    "resource_limit",
                    f"{len(members)} members exceeds max_tasks {limits.max_tasks}",
                )
            declared, per_task = _declared_servers(reader, root_fd, members, limits)
            _check_apps(reader, root_fd, curation, declared, limits)
            _make_directory(root, root / "tasks")
            tasks: list[TaskRecord] = []
            failures: list[ConversionFailure] = []
            entries: dict[str, tuple[LayerEntry, ...]] = {}
            for member in members:
                source_task_id = member.name.rsplit("/", 1)[-1]
                identities = sorted(
                    curation.apps[name].identity
                    for name in per_task.get(source_task_id, ())
                )
                try:
                    # `len(tasks)` rather than the loop index: `_validate_manifest`
                    # requires `task.ordinal == index`, so a failed member has to
                    # close the gap it leaves rather than reserve an ordinal.
                    record, layer = _curate_task(
                        reader,
                        root_fd,
                        store,
                        root,
                        len(tasks),
                        member,
                        identities,
                        job,
                        limits,
                    )
                except _Unconvertible as exc:
                    failures.append(_record_failure(store, root, member, exc))
                    continue
                tasks.append(record)
                entries[record.bundle_path] = layer
            # Apps after tasks, in identity order, so two runs over one tree
            # write the same objects in the same order. Every declared server
            # gets a record even if the only task declaring it failed to
            # convert: `_validate_manifest` requires each task's identities to
            # be a subset of `apps`, never the reverse.
            apps: list[AppRecord] = []
            for name in sorted(declared, key=lambda item: curation.apps[item].identity):
                app_record, app_layer = _curate_app(
                    reader,
                    root_fd,
                    store,
                    root,
                    name,
                    curation.apps[name],
                    declared[name],
                    job,
                    limits,
                )
                apps.append(app_record)
                entries[app_record.component.path] = app_layer
        finally:
            os.close(root_fd)
    except BaseException:
        # Best effort while unwinding: see `_ObjectStore.close`.
        store.close(strict=False)
        raise
    store.close(strict=True)
    failures.sort(key=lambda failure: failure.source_task_id)
    # Exactly the digests the emitted manifest names, computed the way the
    # importer computes its own coverage set. Anything outside it belongs to a
    # member that did not convert.
    referenced = {failure.diagnostic_digest for failure in failures}
    for path in [record.bundle_path for record in tasks] + [
        app.component.path for app in apps
    ]:
        referenced.update(
            entry.digest for entry in entries[path] if entry.digest is not None
        )
    for record in tasks:
        referenced.add(record.bundle_manifest_digest)
        referenced.add(record.validation.evidence_digest)
    for app_record in apps:
        referenced.add(app_record.component.layer_manifest_digest)
    store.prune(referenced)

    try:
        manifest = HarborDatasetManifestV1(
            apps=apps,
            conversion_failures=failures,
            converter=ConverterRecord(
                name=CURATOR_NAME,
                version=CURATOR_VERSION,
                source_commit=None,
                mapping_digest=digest_bytes(
                    rfc8785.dumps(curation.model_dump(mode="json")) + b"\n"
                ),
            ),
            dataset=dataset,
            format_version="ge.harbor-dataset-manifest/v1",
            harbor=curation.harbor,
            objects=sorted(store.records.values(), key=lambda item: item.digest),
            provenance=curation.provenance,
            tasks=tasks,
        )
    except ValidationError as exc:
        raise CurationRefused("manifest_schema_invalid", str(exc)) from exc
    with _refusals(MANIFEST_NAME):
        _validate_manifest(manifest, limits)
    manifest_digest = write_manifest(root, manifest.model_dump(mode="json"))

    unique_bytes = sum(store.blobs.values())
    return CuratedEnvelope(
        root=root,
        manifest=manifest,
        manifest_digest=manifest_digest,
        entries=entries,
        metrics=CurationMetrics(
            file_count=job.files,
            object_count=len(store.blobs),
            logical_bytes=job.logical_bytes,
            unique_bytes=unique_bytes,
            dedup_ratio=job.logical_bytes / unique_bytes if unique_bytes else 1.0,
            largest_file_bytes=store.largest,
            walk_seconds=time.monotonic() - started,
        ),
    )
