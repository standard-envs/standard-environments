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

**Harbor's own descriptors are the only ones honoured.** `tasks/dataset.toml`
and each member's `task.toml` say what a dataset is and what a task is; nothing
else here declares anything. An earlier version of this module read a
side-channel curation file that described each task's MCP servers as catalog
apps, gated the whole dataset on those declarations being complete, and emitted
them as `manifest.apps`. That is gone: an MCP server is not a thing Harbor has
a concept of, so the servers travel as what they are -- bytes inside the task
tree, walked, hashed and linked like every other file. `manifest.apps` and
`task.app_identities` are therefore constant empty lists, which V1 requires the
keys for and this curator has nothing to put in.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import time
import tomllib
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import rfc8785
from pydantic import ValidationError

from ge_api.services.bundles import (
    BundleError,
    harbor_content_digest_from_entries,
    infer_dataset_summary,
    parse_bundle,
    version_plugins,
)
from ge_api.services.dataset_license import (
    LICENSE_EVIDENCE_FILENAMES,
    LicenseCandidate,
    extract_license,
)
from ge_api.services.dataset_source_metadata import SourcePublishedAtKind

# The private names below are imported rather than reimplemented on purpose.
# Every one of them is an algorithm the importer re-derives and compares against
# what the curator declared -- path rules, topology projection, manifest
# invariants, stat identity, short-write handling. A second copy of any of them
# is a value that agrees today and disagrees after one edit, with the symptom
# arriving as a refusal in a different milestone.
from ge_api.services.harbor_dataset_import import (
    MANIFEST_NAME,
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
from ge_api.services.task_taxonomy import extract_taxonomy
from ge_cli_core.harbor.scaffold import SUPPORTED_HARBOR_VERSION
from ge_core.file_digest import sha256_file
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
from ge_core.publish_progress import file_done, task_done

__all__ = [
    "MANIFEST_NAME",
    "CuratedEnvelope",
    "CurationMetrics",
    "BundleLicense",
    "CurationRefused",
    "curate_dataset",
    "digest_bytes",
    "prune_pool",
    "read_bundle_license",
    "write_manifest",
    "write_object",
]

logger = logging.getLogger(__name__)

#: The curator is its own converter and its own validator: nothing else touched
#: these bytes between the strict tree and the envelope, so naming a third party
#: in either record would be a claim about work that did not happen.
CURATOR_NAME = "ge-harbor-dataset-curate"
CURATOR_VERSION = "1.0.0"

#: `ConverterRecord.mapping_digest`. There is no mapping table any more: the
#: conversion is a walk of the tree Harbor already describes, so the digest is
#: taken over a document that says exactly that rather than over a file that
#: used to hold per-app declarations.
MAPPING_DIGEST = digest_bytes(
    rfc8785.dumps(
        {"converter": CURATOR_NAME, "mapping": "identity", "version": CURATOR_VERSION}
    )
    + b"\n"
)

#: Harbor's own dataset descriptor, and the only file the curator reads outside
#: a task tree. Its `[[tasks]]` order is the ordinal order.
DATASET_TOML = PurePosixPath("tasks/dataset.toml")
DEFAULT_SOURCE_TASKS_PATH = PurePosixPath("tasks")

_CHUNK = 1024 * 1024
_STAGING = ".curate-staging"

#: Sibling of every run's own `objects/`: `out_root.parent`, which is
#: `dataset_envelope_root` for every real caller. No setting needed.
_POOL_DIRNAME = ".pool"
_DIGEST_CACHE_FILENAME = ".digest-cache.jsonl"

#: Emitted directories are chmod'ed rather than left to the umask. Directory
#: entries carry no mode in a layer manifest and `harbor_content_digest` hashes
#: files only, so this changes no digest -- but two machines with different
#: umasks should not produce envelopes that differ on disk.
_DIR_MODE = 0o755

#: A content digest, spelled the way V1's `Digest` spells it. `tasks/dataset.toml`
#: declares one per member, and the *shape* is the only part of that declaration
#: the curator enforces: a well-formed declaration that disagrees with the tree
#: is recorded as `declared_digest_stale` evidence (every member of the real
#: `apex-agents` mount is exactly that, because the worlds are unpacked into
#: `environment/` after `harbor add` wrote the digests), while a declaration that
#: is not a digest at all cannot describe any tree and is a conversion failure.
_DECLARED_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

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
    a resource limit, a source tree moving under the walk, an envelope path
    already occupied -- nothing downstream of it is trustworthy, so nothing
    downstream of it happens. This is about one member: the corpus is what it is, the
    member is not convertible, and an envelope that silently dropped it would
    be indistinguishable from one whose converter has a bug. It becomes a
    `ConversionFailure` in the manifest with a category from V1's closed list
    and a diagnostic object stating what was actually wrong.
    """

    def __init__(self, category: FailureCategory, detail: str) -> None:
        self.category: FailureCategory = category
        self.detail = detail
        super().__init__(f"{category}: {detail}")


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
    #: Files served from the digest cache/pool without a read, vs. files read.
    #: `cache_hits + cache_misses == file_count`.
    cache_hits: int
    cache_misses: int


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


def _fanout_path(root: Path, hexdigest: str) -> Path:
    """The two-level `aa/bb/<hex>` sharding every digest-addressed tree uses."""
    return root / hexdigest[:2] / hexdigest[2:4] / hexdigest


def _object_path(root: Path, digest: str) -> Path:
    return _fanout_path(root / "objects/sha256", digest.removeprefix("sha256:"))


def _pool_object_path(pool_root: Path, digest: str) -> Path:
    """Where a blob would live in the cross-run pool at `pool_root`.
    Same fanout `_object_path` uses, rooted directly at `pool_root`."""
    return _fanout_path(pool_root, digest.removeprefix("sha256:"))


def _pool_path_is_trustworthy(pool_root: Path, pool_path: Path) -> bool:
    """False if `pool_root` or any directory between it and `pool_path`'s
    parent is a symlink -- the leaf itself is checked separately, by `lstat`."""
    current = pool_root
    if current.is_symlink():
        return False
    for part in pool_path.relative_to(pool_root).parts[:-1]:
        current = current / part
        if current.is_symlink():
            return False
    return True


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
    """`sha256:<hex>` and size of one file, streamed by `sha256_file`."""
    hexdigest, size = sha256_file(path)
    return f"sha256:{hexdigest}", size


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


#: The source identity and change timestamps carried by each digest-cache row.
_CacheKey = tuple[int, int, int, int, int]


def _cache_key(path_stat: os.stat_result) -> _CacheKey:
    """Read the source stat fields that identify a cache entry."""
    return (
        path_stat.st_dev,
        path_stat.st_ino,
        path_stat.st_size,
        path_stat.st_mtime_ns,
        path_stat.st_ctime_ns,
    )


def _predates_reference(key: _CacheKey, reference_ctime_ns: int) -> bool:
    """Require the file's change timestamps to predate the recording reference."""
    return max(key[3], key[4]) < reference_ctime_ns


class _DigestCache:
    """Persist source digests whose stat identity predates a same-device reference.
    Staging remains available when the cache cannot be read or written."""

    def __init__(self, path: Path) -> None:
        """Load digests with a qualifying reference saved at recording time."""
        self._path = path
        self._entries: dict[_CacheKey, str] = {}
        try:
            #: `O_NOFOLLOW`: a symlinked cache file must never be read from or
            #: (in `record`) written to wherever it actually points.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                chunks: list[bytes] = []
                while chunk := os.read(fd, _CHUNK):
                    chunks.append(chunk)
                raw = b"".join(chunks)
            finally:
                os.close(fd)
        except OSError:
            return
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                key: _CacheKey = (
                    int(row["dev"]),
                    int(row["ino"]),
                    int(row["size"]),
                    int(row["mtime_ns"]),
                    int(row["ctime_ns"]),
                )
                digest = row["digest"]
                reference_ctime_ns = row["reference_ctime_ns"]
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                # One bad line -- a partial append from a crashed process, a
                # hand-edited file -- must not cost every entry beside it.
                continue
            if (
                isinstance(digest, str)
                and _DECLARED_DIGEST.fullmatch(digest)
                and type(reference_ctime_ns) is int
                and _predates_reference(key, reference_ctime_ns)
            ):
                self._entries[key] = digest

    def lookup(self, path_stat: os.stat_result) -> str | None:
        """Reuse a digest only for the previously qualified stat identity."""
        return self._entries.get(_cache_key(path_stat))

    def record(
        self, path_stat: os.stat_result, digest: str, reference_ctime_ns: int
    ) -> None:
        """Append a digest and the same-device reference sampled before hashing."""
        key = _cache_key(path_stat)
        if not _predates_reference(key, reference_ctime_ns) or (
            self._entries.get(key) == digest
        ):
            return
        self._entries[key] = digest
        row = {
            "dev": key[0],
            "ino": key[1],
            "size": key[2],
            "mtime_ns": key[3],
            "ctime_ns": key[4],
            "digest": digest,
            "reference_ctime_ns": reference_ctime_ns,
        }
        line = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
        try:
            fd = os.open(
                self._path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                0o644,
            )
        except OSError:
            return
        try:
            _write_all(fd, line)
        except OSError:
            pass
        finally:
            os.close(fd)


def prune_pool(pool_root: Path, referenced: set[str]) -> int:
    """Remove every pool object whose digest is not in `referenced`.
    Never follows a symlink at any level; not wired into `curate_dataset`."""
    removed = 0
    if pool_root.is_symlink() or not pool_root.is_dir():
        return removed
    for prefix in pool_root.iterdir():
        if prefix.is_symlink() or not prefix.is_dir():
            continue
        for shard in prefix.iterdir():
            if shard.is_symlink() or not shard.is_dir():
                continue
            for entry in shard.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    continue
                if f"sha256:{entry.name}" in referenced:
                    continue
                entry.unlink(missing_ok=True)
                removed += 1
    return removed


class _ObjectStore:
    """Digest-keyed object store whose objects are also the envelope's files."""

    def __init__(
        self,
        root: Path,
        *,
        pool_root: Path | None = None,
        cache: _DigestCache | None = None,
    ) -> None:
        """Prepare the envelope's staging area and seed its device reference."""
        self.root = root
        self.blobs: dict[str, int] = {}
        self.records: dict[str, ObjectRecord] = {}
        self.largest = 0
        self._staging = root / _STAGING
        _make_directory(root, self._staging)
        self._reference_by_device: dict[int, int] = {}
        with contextlib.suppress(OSError):
            self.observe_reference(self._staging.lstat())
        self._sequence = 0
        #: Unique per instance so two `_ObjectStore`s sharing `.curate-staging`
        #: never collide on `incoming-<sequence>` (abstentionbench 2b13578c).
        self._invocation = uuid.uuid4().hex
        #: `(digest, mode)` -> an existing file to hardlink from. One inode
        #: carries one mode, so identical bytes at two modes need two inodes.
        self._links: dict[tuple[str, int], Path] = {}
        self._pool_root = pool_root
        self._cache = cache
        #: Files whose bytes were proven identical by `cache`/`pool_root` and
        #: never read, versus files that went through `_stage`.
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_hit_bytes = 0

    def observe_reference(self, observed: os.stat_result) -> int:
        """Return the latest ctime observed so far on this device."""
        device = observed.st_dev
        ctime_ns = observed.st_ctime_ns
        reference = max(self._reference_by_device.get(device, ctime_ns), ctime_ns)
        self._reference_by_device[device] = reference
        return reference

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
        plugin_entries: Sequence[LayerEntry] | None = None,
    ) -> LayerEntry:
        """Hash one source file once, store it if new, and link it into place.
        "Once" now allows for zero: see `_absorb_from_pool`."""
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
        staging: Path | None = None
        # A later observation cannot qualify a digest from an earlier read.
        reference_ctime_ns = self.observe_reference(path_stat)
        cacheable = plugin_entries is None
        cached = self._absorb_from_pool(path_stat) if cacheable else None
        if cached is not None and relative == "task.toml":
            raw = _object_path(self.root, cached[0]).read_bytes()
            if version_plugins(raw, ()) != raw:
                cached = None
        if cached is not None:
            digest, size = cached
            #: `_stage`'s post-read identity check, for the path that never reads.
            after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not _same_stat(path_stat, after):
                raise CurationRefused("member_replaced", display)
        else:
            digest, size, staging = self._stage(
                parent_fd, name, display, path_stat, limits
            )
            if relative == "task.toml":
                raw = staging.read_bytes()
                versioned = version_plugins(raw, plugin_entries or ())
                if versioned != raw:
                    cacheable = False
                    staging.write_bytes(versioned)
                    digest, size = digest_bytes(versioned), len(versioned)
        task.logical_bytes += size
        job.logical_bytes += size
        if (
            size > limits.max_file_bytes
            or task.logical_bytes > limits.max_task_bytes
            or job.logical_bytes > limits.max_job_bytes
        ):
            if staging is not None:
                staging.unlink(missing_ok=True)
            raise CurationRefused("resource_limit", display)
        self.largest = max(self.largest, size)
        if staging is not None:
            self._place(digest, size, staging)
            if self._cache is not None and cacheable:
                self._cache.record(path_stat, digest, reference_ctime_ns)
            self.cache_misses += 1
        else:
            self.cache_hits += 1
            self.cache_hit_bytes += size
        self._materialise(digest, mode, target, display)
        file_done()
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
        staging = self._staging / f"incoming-{self._invocation}-{self._sequence}"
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
        self._link_into_pool(digest, target)

    def _link_into_pool(self, digest: str, source: Path) -> None:
        """Best-effort: make this object available to every future run.
        Any failure, including a concurrent writer's EEXIST, is swallowed."""
        if self._pool_root is None:
            return
        pool_path = _pool_object_path(self._pool_root, digest)
        if not _pool_path_is_trustworthy(self._pool_root, pool_path):
            return
        if pool_path.exists():
            return
        try:
            _make_directory(self._pool_root, pool_path.parent)
            os.link(source, pool_path)
        except OSError:
            pass

    def _absorb_from_pool(self, path_stat: os.stat_result) -> tuple[str, int] | None:
        """Look up this file's digest without reading it, if it is proven.
        Corrupt, symlinked, or vanished pool entries fall back to `_stage`."""
        if self._cache is None or self._pool_root is None:
            return None
        digest = self._cache.lookup(path_stat)
        if digest is None:
            return None
        if self.blobs.get(digest) == path_stat.st_size:
            #: Already proven earlier in this run; re-verifying the pool for
            #: every duplicate would cost the read this cache exists to avoid.
            return digest, path_stat.st_size
        pool_path = _pool_object_path(self._pool_root, digest)
        if not _pool_path_is_trustworthy(self._pool_root, pool_path):
            #: A symlinked ancestor means the leaf could resolve anywhere; do
            #: not stat, hash, or unlink it -- just fall back, untouched.
            return None
        try:
            #: `lstat`, not `stat`: a pool entry replaced by a symlink must
            #: never be trusted, hashed, or hardlinked as if it were the blob.
            pool_stat = pool_path.lstat()
            if (
                not stat.S_ISREG(pool_stat.st_mode)
                or pool_stat.st_size != path_stat.st_size
            ):
                raise CurationRefused("pool_entry_invalid", str(pool_path))
            _verify_object(pool_path, digest, path_stat.st_size)
        except (OSError, CurationRefused):
            #: Best-effort self-heal: this entry is confirmed bad, so the next
            #: successful placement can repair it instead of failing forever.
            with contextlib.suppress(OSError):
                pool_path.unlink(missing_ok=True)
            return None
        try:
            self._place_from_pool(digest, path_stat.st_size, pool_path)
        except (OSError, CurationRefused):
            #: `pool_path` just verified good; a failure here is unrelated to
            #: it (a race, or this run's own target failing verification).
            return None
        return digest, path_stat.st_size

    def _place_from_pool(self, digest: str, size: int, pool_path: Path) -> None:
        """`_place`'s bookkeeping for an already hash-verified pool object.
        `target.exists()` is this envelope's own state; that case still hard-refuses."""
        target = _object_path(self.root, digest)
        if digest in self.blobs:
            return
        if target.exists():
            _verify_object(target, digest, size)
        else:
            _make_directory(self.root, target.parent)
            os.link(pool_path, target)
            target.chmod(REGULAR_MODE)
        #: Before mutating state: a kind conflict is a real curator bug, not a
        #: cache-fallback trigger, and must not be caught with `blobs` half-set.
        self.record(digest, size, "blob", None)
        self.blobs[digest] = size
        self._links[(digest, REGULAR_MODE)] = target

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
            domain=table.get("domain"),
            category=table.get("category"),
            source_revision=SourceRevision(
                kind="sha256", value=hashlib.sha256(raw).hexdigest()
            ),
        )
    except ValidationError as exc:
        raise CurationRefused("dataset_toml_invalid", str(exc)) from exc
    return record, tuple(parsed)


def _dataset_readme_taxonomy(
    reader: LocalManifestReader,
    root_fd: int,
    limits: ImportLimits,
    dataset: DatasetRecord,
    source_tasks_path: PurePosixPath,
) -> DatasetRecord:
    """Fill missing dataset taxonomy from explicit README markers only."""
    readmes: dict[str, str] = {}
    for path in (PurePosixPath("README.md"), source_tasks_path / "README.md"):
        try:
            content = reader.read_manifest(root_fd, path, limits)
        except _Refusal:
            continue
        readmes[path.as_posix()] = content.decode("utf-8", errors="replace")
    extracted = extract_taxonomy(
        task={},
        dataset=dataset.model_dump(mode="python"),
        readmes=readmes,
        dataset_id=dataset.name,
    )
    return dataset.model_copy(
        update={
            "domain": dataset.domain
            or (extracted.domain.raw_value if extracted.domain is not None else None),
            "category": dataset.category
            or (
                extracted.category.raw_value if extracted.category is not None else None
            ),
        }
    )


def _check_license_evidence(
    path: PurePosixPath, content: bytes, evidence: Mapping[str, str]
) -> None:
    """Refuse a license file edited, added, or undeclared since admission read it."""
    if evidence.get(path.as_posix()) != digest_bytes(content):
        raise CurationRefused("license_evidence_mismatch", path.as_posix())


def _check_undeclared_candidate_refusal(
    path: PurePosixPath, exc: _Refusal, evidence: Mapping[str, str]
) -> None:
    """An undeclared candidate refused for any reason but missing is not absent."""
    if path.as_posix() in evidence or isinstance(exc.__cause__, FileNotFoundError):
        return
    raise CurationRefused("license_evidence_mismatch", path.as_posix())


def _dataset_readme_license(
    reader: LocalManifestReader,
    root_fd: int,
    limits: ImportLimits,
    dataset: DatasetRecord,
    source_tasks_path: PurePosixPath,
    license_evidence: Mapping[str, str] | None = None,
) -> tuple[str, str | None]:
    """Extract an SPDX license, but only when the receipt declares evidence.
    Omitted or empty evidence is UNKNOWN by design (134); never read unattested."""
    if not license_evidence:
        return "UNKNOWN", None
    read_paths: set[str] = set()
    readmes: dict[str, str] = {}
    license_files: dict[str, str] = {}
    evidence_bytes = 0
    for path, is_readme in _license_candidates(source_tasks_path):
        try:
            content = reader.read_manifest(root_fd, path, limits)
        except _Refusal as exc:
            _check_undeclared_candidate_refusal(path, exc, license_evidence)
            continue
        evidence_bytes += len(content)
        if evidence_bytes > limits.max_license_evidence_bytes:
            raise CurationRefused("license_evidence_too_large", path.as_posix())
        read_paths.add(path.as_posix())
        _check_license_evidence(path, content, license_evidence)
        texts = readmes if is_readme else license_files
        texts[path.as_posix()] = content.decode("utf-8", errors="replace")
    _check_no_evidence_file_disappeared(license_evidence, read_paths)
    return _license_fields(dataset.name, extract_license(readmes, license_files))


def _license_candidates(
    source_tasks_path: PurePosixPath,
) -> tuple[tuple[PurePosixPath, bool], ...]:
    """Every path a dataset's licence may be read from, once each, flagged when a
    README; a tasks path that is the bundle root names the same four files."""
    return tuple(
        (path, name == "README.md")
        for name in LICENSE_EVIDENCE_FILENAMES
        for path in dict.fromkeys((PurePosixPath(name), source_tasks_path / name))
    )


def _license_fields(
    dataset_name: str, candidate: LicenseCandidate | None
) -> tuple[str, str | None]:
    """The `license_expression` and `license_source` a publication records."""
    if candidate is None:
        return "UNKNOWN", None
    return (
        candidate.expression,
        f"urn:ge:harbor-dataset-license:{dataset_name}:{candidate.source}",
    )


@dataclass(frozen=True, slots=True)
class BundleLicense:
    """What a bundle's own README/LICENSE files state, with a digest per file read."""

    expression: str
    source: str | None
    evidence: tuple[tuple[str, str], ...]


def read_bundle_license(
    source_root: Path | str,
    dataset_name: str,
    source_tasks_path: PurePosixPath,
    limits: ImportLimits | None = None,
) -> BundleLicense:
    """Read a bundle's licence with no receipt, for the operator's licence refresh.
    Curation never calls this: it reads only the evidence a receipt pinned (134)."""
    limits = limits or ImportLimits()
    reader = LocalManifestReader()
    with _refusals(str(source_root)):
        root_fd = reader.open_root(Path(source_root))
    readmes: dict[str, str] = {}
    license_files: dict[str, str] = {}
    evidence: list[tuple[str, str]] = []
    evidence_bytes = 0
    try:
        for path, is_readme in _license_candidates(source_tasks_path):
            try:
                content = reader.read_manifest(root_fd, path, limits)
            except _Refusal as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    continue
                raise CurationRefused(exc.code, path.as_posix()) from exc
            # The aggregate bound admission holds declared evidence to (134).
            evidence_bytes += len(content)
            if evidence_bytes > limits.max_license_evidence_bytes:
                raise CurationRefused("license_evidence_too_large", path.as_posix())
            evidence.append((path.as_posix(), digest_bytes(content)))
            texts = readmes if is_readme else license_files
            texts[path.as_posix()] = content.decode("utf-8", errors="replace")
    finally:
        os.close(root_fd)
    expression, source = _license_fields(
        dataset_name, extract_license(readmes, license_files)
    )
    return BundleLicense(expression, source, tuple(evidence))


def _check_no_evidence_file_disappeared(
    evidence: Mapping[str, str], read_paths: set[str]
) -> None:
    """Refuse a declared license file deleted after admission (P2-a)."""
    for declared_path in evidence:
        if declared_path not in read_paths:
            raise CurationRefused("license_evidence_mismatch", declared_path)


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
    # Process the team declaration after its dependencies so the layer receipt
    # includes the same task.toml a direct upload would store.
    team = not prefix and "team" in names
    for name in sorted(names, key=lambda n: (team and n == "task.toml", n)):
        relative = f"{prefix}/{name}" if prefix else name
        display = f"{bundle_path}/{relative}"
        with _refusals(display):
            _relative_parts(relative, limits)
        try:
            path_stat = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        except OSError as exc:
            # A name the directory listing returned and the lookup will not
            # resolve is not a name that was *replaced*, and calling it that
            # sends whoever reads the refusal hunting for a corpus mutating
            # under the walk. Measured on the real APEX export over SMB: 117
            # files across 37 members whose names carry combining diacritics
            # return ENOENT here, because the macOS client passes the server's
            # NFD bytes through `readdir` and normalizes to NFC before putting
            # a name on the wire. The errno is what tells that apart from a
            # permission problem or a disappearing mount, so it travels.
            raise CurationRefused(
                "member_unreadable",
                f"{display}: {exc.strerror} (errno {exc.errno})",
            ) from exc
        if stat.S_ISDIR(path_stat.st_mode):
            store.observe_reference(path_stat)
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
                    plugin_entries=entries if team and name == "task.toml" else None,
                )
            )
        else:
            raise CurationRefused("path_forbidden", display)
    if team:
        entries.sort(key=lambda entry: PurePosixPath(entry.path))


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
    job: _Counters,
    limits: ImportLimits,
    source_tasks_path: PurePosixPath,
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
        source_fd = reader._open_directory(
            root_fd, (*source_tasks_path.parts, source_task_id)
        )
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

    # `entries` already named every file's digest during the walk above;
    # re-opening `target` to hash it again would be a second read of bytes.
    bundle_digest = harbor_content_digest_from_entries(target, entries)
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
            # Same constant-empty reason as `manifest.apps`.
            app_identities=[],
        )
    except ValidationError as exc:
        raise CurationRefused("task_record_invalid", f"{bundle_path}: {exc}") from exc
    task_done()
    return record, tuple(entries)


def curate_dataset(
    source_root: Path | str,
    out_root: Path | str,
    *,
    limits: ImportLimits | None = None,
    limit: int | None = None,
    source_tasks_path: PurePosixPath = DEFAULT_SOURCE_TASKS_PATH,
    source_upstream: str | None = None,
    source_published_at: datetime | None = None,
    source_published_at_source: str | None = None,
    source_published_at_kind: SourcePublishedAtKind | None = None,
    product_metadata: Mapping[str, str | None] | None = None,
    license_evidence: Mapping[str, str] | None = None,
) -> CuratedEnvelope:
    """Turn a strict Harbor dataset tree into a deterministic V1 envelope."""
    limits = limits or ImportLimits()
    if source_tasks_path.is_absolute() or any(
        part in {"", ".", ".."} for part in source_tasks_path.parts
    ):
        raise CurationRefused(
            "path_forbidden", f"source tasks path {source_tasks_path}"
        )
    with _refusals(source_tasks_path.as_posix()):
        _relative_parts(source_tasks_path.as_posix(), limits)
    source_manifest_path = source_tasks_path / "dataset.toml"
    started = time.monotonic()
    source = Path(source_root)
    root = Path(out_root)
    _make_directory(root, root)
    #: `root.parent` is `dataset_envelope_root` for every real caller, so the
    #: pool and cache need no setting of their own to be shared here.
    pool_root = root.parent / _POOL_DIRNAME
    digest_cache = _DigestCache(root.parent / _DIGEST_CACHE_FILENAME)

    reader = LocalManifestReader()
    store = _ObjectStore(root, pool_root=pool_root, cache=digest_cache)
    job = _Counters()
    with _refusals(str(source)):
        root_fd = reader.open_root(source)
    try:
        try:
            with _refusals(source_manifest_path.as_posix()):
                raw = reader.read_manifest(root_fd, source_manifest_path, limits)
            with contextlib.suppress(_Refusal, OSError):
                tasks_fd = reader._open_directory(root_fd, source_tasks_path.parts)
                try:
                    manifest_stat = os.stat(
                        source_manifest_path.name,
                        dir_fd=tasks_fd,
                        follow_symlinks=False,
                    )
                    if stat.S_ISREG(manifest_stat.st_mode):
                        store.observe_reference(manifest_stat)
                finally:
                    os.close(tasks_fd)
            dataset, members = _dataset_record(raw)
            dataset = _dataset_readme_taxonomy(
                reader, root_fd, limits, dataset, source_tasks_path
            )
            license_expression, license_source = _dataset_readme_license(
                reader, root_fd, limits, dataset, source_tasks_path, license_evidence
            )
            if product_metadata is not None:
                dataset = dataset.model_copy(
                    update={
                        "title": product_metadata.get("title"),
                        "description": product_metadata.get("summary"),
                        "domain": product_metadata.get("domain"),
                        "category": product_metadata.get("category"),
                    }
                )
            if limit is not None:
                if limit < 1:
                    raise CurationRefused("limit_invalid", f"--limit {limit}")
                members = members[:limit]
            if limits.max_tasks is not None and len(members) > limits.max_tasks:
                # The one limit the importer can only reach after the walk. The
                # member count is known from the descriptor, so refusing here costs
                # nothing and saves reading a corpus that was never going to import.
                raise CurationRefused(
                    "resource_limit",
                    f"{len(members)} members exceeds max_tasks {limits.max_tasks}",
                )
            _make_directory(root, root / "tasks")
            tasks: list[TaskRecord] = []
            failures: list[ConversionFailure] = []
            entries: dict[str, tuple[LayerEntry, ...]] = {}
            for member in members:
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
                        job,
                        limits,
                        source_tasks_path,
                    )
                except _Unconvertible as exc:
                    failures.append(_record_failure(store, root, member, exc))
                    # A failed member counts too, so `tasks` reaches its total.
                    task_done()
                    continue
                tasks.append(record)
                entries[record.bundle_path] = layer
        finally:
            os.close(root_fd)
    except BaseException:
        # Best effort while unwinding: see `_ObjectStore.close`.
        store.close(strict=False)
        raise
    store.close(strict=True)
    failures.sort(key=lambda failure: failure.source_task_id)
    if dataset.description is None or not dataset.description.strip():
        dataset = dataset.model_copy(
            update={
                "description": infer_dataset_summary(
                    dataset.name,
                    dataset.description,
                )
            }
        )
    # Exactly the digests the emitted manifest names, computed the way the
    # importer computes its own coverage set. Anything outside it belongs to a
    # member that did not convert.
    referenced = {failure.diagnostic_digest for failure in failures}
    for record in tasks:
        referenced.add(record.bundle_manifest_digest)
        referenced.add(record.validation.evidence_digest)
        referenced.update(
            entry.digest
            for entry in entries[record.bundle_path]
            if entry.digest is not None
        )
    store.prune(referenced)

    try:
        manifest = HarborDatasetManifestV1(
            # V1 requires the key and this curator never fills it: an MCP
            # server is not a thing Harbor has a concept of, so the servers
            # travel as the bytes they are, inside the task trees that carry
            # them. See the module docstring.
            apps=[],
            conversion_failures=failures,
            converter=ConverterRecord(
                name=CURATOR_NAME,
                version=CURATOR_VERSION,
                source_commit=None,
                mapping_digest=MAPPING_DIGEST,
            ),
            dataset=dataset,
            format_version="ge.harbor-dataset-manifest/v1",
            # `ge_cli_core.harbor.scaffold` already owns this number and already
            # checks it against `pinned_harbor_version()`, so a copy here would
            # be a third spelling of the pin that nothing checks. Not read off
            # the machine at runtime: that would put the build environment into
            # a document whose digest has to match across machines, and
            # Harbor's own `tasks/dataset.toml` records no version to read.
            harbor=HarborRecord(version=SUPPORTED_HARBOR_VERSION, source_commit=None),
            objects=sorted(store.records.values(), key=lambda item: item.digest),
            provenance=ProvenanceRecord(
                upstream=(source_upstream or f"urn:ge:harbor-dataset:{dataset.name}"),
                license_expression=license_expression,
                license_source=license_source,
                source_digest=f"sha256:{dataset.source_revision.value}",
                source_published_at=source_published_at,
                source_published_at_source=source_published_at_source,
                source_published_at_kind=source_published_at_kind,
                notices=[],
            ),
            tasks=tasks,
        )
    except ValidationError as exc:
        raise CurationRefused("manifest_schema_invalid", str(exc)) from exc
    with _refusals(MANIFEST_NAME):
        _validate_manifest(manifest, limits)
    manifest_document = manifest.model_dump(mode="json")
    for optional_field in (
        "source_published_at",
        "source_published_at_source",
        "source_published_at_kind",
    ):
        if getattr(manifest.provenance, optional_field) is None:
            # Optional provenance fields stay absent when None for byte-compatibility.
            manifest_document["provenance"].pop(optional_field)
    manifest_digest = write_manifest(root, manifest_document)

    unique_bytes = sum(store.blobs.values())
    logger.info(
        "curate_dataset %s: cache_hits=%d cache_misses=%d cache_hit_bytes=%d",
        dataset.name,
        store.cache_hits,
        store.cache_misses,
        store.cache_hit_bytes,
    )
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
            cache_hits=store.cache_hits,
            cache_misses=store.cache_misses,
        ),
    )
