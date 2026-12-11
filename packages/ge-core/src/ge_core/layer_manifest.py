"""Canonical, validated manifests for directory-shaped CAS objects."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from ge_core.file_digest import sha256_file

if TYPE_CHECKING:
    from ge_core.ports.storage import ObjectStorage, StoredObject

VERSION = 3
LEGACY_VERSION = 2
#: Written only for a tree holding a file link, so link-free digests do not move.
LINK_VERSION = 4
CONTENT_TYPE = "application/vnd.ge.layer-manifest+json"
#: A run folder's own record of the paths `put_run_tree` left out of its tree.
UNSHIPPED_PATHS = "unshipped-paths.json"
REGULAR_MODE = 0o644
EXECUTABLE_MODE = 0o755
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_UNSAFE_PARTS = frozenset({"", ".", ".."})
_MODE_TO_TEXT = {REGULAR_MODE: "0644", EXECUTABLE_MODE: "0755"}
_TEXT_TO_MODE = {text: mode for mode, text in _MODE_TO_TEXT.items()}


class LayerManifestError(ValueError):
    """A manifest is malformed or describes an unsafe tree."""


@dataclass(frozen=True, slots=True)
class LayerEntry:
    """One file or directory of a layered tree; `link` is a file link's text."""

    path: str
    digest: str | None = None
    size: int | None = None
    directory: bool = False
    mode: int | None = None
    link: str | None = None


def selected_entries(
    entries: Sequence[LayerEntry], select: Callable[[LayerEntry], bool] | None
) -> Sequence[LayerEntry]:
    """445: the entries a selective materialisation rebuilds; all when unselective."""
    return entries if select is None else [entry for entry in entries if select(entry)]


def digest_bytes(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


#: 2026-12-03 Codex review (`two-vm-gcp-batch.md`): decoding a 29 MB manifest
#: whole held ~600 MiB on the shared worker, so layer manifests cap at 32 MiB.
MAX_LAYER_MANIFEST_BYTES = 32 * 1024 * 1024
#: Upper bound on the encoded bytes one entry adds beyond its quoted path
#: (digest, mode, size, keys, braces) with the document envelope absorbed.
_MANIFEST_ENTRY_OVERHEAD = 160


def manifest_entry_bytes(relative: str) -> int:
    """The manifest bytes one entry at `relative` is charged: its path as `_encode`
    writes it (JSON-escaped, quoted) plus the per-entry overhead bound."""
    return len(json.dumps(relative)) + _MANIFEST_ENTRY_OVERHEAD


#: Prefix of the bytes an internal symlink's entry digests, beside its link text.
_SYMLINK_DIGEST_PREFIX = b"ge-symlink\0"


#: Links one link may pass through before it counts as a loop.
_MAX_LINK_HOPS = 40


def _link_parts(link: Path, relative: str) -> list[str]:
    """A link's text as parts; any anchored text (`/`, POSIX `//`) leaves the tree."""
    text = PurePosixPath(os.readlink(link))
    if text.anchor:
        raise LayerManifestError(f"tree symlink leaves the tree: {relative!r}")
    return list(text.parts)


def _link_target(root: Path, path: Path) -> Path:
    """Where link *path* lands, walked inside *root* only (never by the host's path to
    it); an absolute, climbing, looping or directory-naming link raises."""
    relative = path.relative_to(root).as_posix()
    parts = list(path.parent.relative_to(root).parts)
    pending = _link_parts(path, relative)
    hops = 0
    while pending:
        part = pending.pop(0)
        if part == ".." and not parts:
            raise LayerManifestError(f"tree symlink leaves the tree: {relative!r}")
        if part == "..":
            parts.pop()
            continue
        parts.append(part)
        current = root.joinpath(*parts)
        if current.is_symlink():
            hops += 1
            if hops > _MAX_LINK_HOPS:
                raise LayerManifestError(f"tree symlink loops: {relative!r}")
            parts.pop()
            pending[:0] = _link_parts(current, relative)
    target = root.joinpath(*parts)
    if target.is_dir():
        raise LayerManifestError(f"tree symlink names a directory: {relative!r}")
    return target


def _link_fingerprint(relative: str, text: bytes) -> LayerEntry:
    """A link as a tree fingerprint records it: by its text, never its target."""
    return LayerEntry(
        path=relative,
        digest=digest_bytes(_SYMLINK_DIGEST_PREFIX + text),
        size=len(text),
        mode=REGULAR_MODE,
    )


def _symlink_entry(root: Path, path: Path, relative: str) -> LayerEntry:
    """An entry digesting an in-tree link's text; `_link_target` sets the rules."""
    _link_target(root, path)
    return _link_fingerprint(relative, os.fsencode(os.readlink(path)))


def fingerprint_entries(entries: Sequence[LayerEntry]) -> list[LayerEntry]:
    """Shipped entries as a rehash of their materialised tree sees them, so a digest
    of either shape agrees: each link by its text, as `tree_entries` records it."""
    return [
        entry
        if entry.link is None
        else _link_fingerprint(entry.path, os.fsencode(entry.link))
        for entry in entries
    ]


@dataclass(frozen=True, slots=True)
class LayeredSource:
    """A directory as a layered put stores it: each path in walk order with the file
    holding its bytes (None for a directory), and the paths it leaves out."""

    paths: list[tuple[str, Path | None]]
    left_out: list[str]
    links: dict[str, str]


def _linked_file(root: Path, path: Path) -> Path | None:
    """The regular file in-tree link *path* lands on; None for any other link."""
    try:
        target = _link_target(root, path)
        return target if stat.S_ISREG(target.lstat().st_mode) else None
    except (LayerManifestError, OSError):
        return None


def _link_scope(source: Path, path: Path) -> Path:
    """Where a run tree's link must land: its own trial (`jobs/<job>/<trial>`), never
    the folder's own files or another trial; the whole tree outside any trial."""
    # `put_run_tree` is the one caller passing resolve_links, so its rule sits here;
    # a policy argument through the storage port would carry it into every adapter.
    from ge_core.harbor.evidence import LOCAL_JOBS_SUBDIR

    parts = path.relative_to(source).parts
    if len(parts) > 3 and parts[0] == LOCAL_JOBS_SUBDIR:
        return source.joinpath(*parts[:3])
    return source


def layered_source(source: Path, *, resolve_links: bool = False) -> LayeredSource:
    """Walk *source* for a layered put. A link or special file raises; with
    *resolve_links* a link to a file in its `_link_scope` ships as it, the rest out."""
    paths: list[tuple[str, Path | None]] = []
    left_out: list[str] = []
    links: dict[str, str] = {}
    for path in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        relative = path.relative_to(source).as_posix()
        if not path.is_symlink() and path.is_dir():
            paths.append((relative, None))
        elif not path.is_symlink() and path.is_file():
            paths.append((relative, path))
        elif not resolve_links:
            raise ValueError(f"layered directories require regular paths: {path}")
        elif (
            path.is_symlink()
            and (target := _linked_file(_link_scope(source, path), path)) is not None
        ):
            paths.append((relative, target))
            # A link stays one only where its text lands on its target: crossing a
            # directory link, which no tree keeps, would dangle once materialised.
            # Review (Codex, PR 1299): a link to a link ships as bytes too, the right
            # content and what every link did before v4; only a tracked chain notices.
            text = os.readlink(path)
            landing = posixpath.normpath(
                posixpath.join(posixpath.dirname(relative), text)
            )
            if landing == target.relative_to(source).as_posix():
                links[relative] = text
        else:
            left_out.append(relative)
    return LayeredSource(paths, left_out, links)


def tree_entries(
    root: Path,
    *,
    max_bytes: int | None = None,
    max_entries: int | None = None,
    max_manifest_bytes: int | None = None,
    internal_symlinks: bool = False,
) -> list[LayerEntry]:
    """The layer entries `LocalManifestReader.snapshot_tree` would produce.

    Same rule the reader applies: directories carry no metadata, files carry
    content digest, size, and a mode normalised to 0644/0755 by the execute
    bit alone.

    Symlinks and other non-regular entries are refused (bar the fingerprint-only
    `internal_symlinks` opt-in); the reader refuses them, so a writer reading
    through one would describe a tree the reader will not accept -- and the tree
    that produced it would no longer be the tree anyone could reconstruct.
    """
    entries: list[LayerEntry] = []
    total = 0
    manifest_bytes = 0
    paths: list[Path] = []
    # Bound on stat alone, before a single byte is read or the path list is
    # sorted; empty files bypass the byte bound, hence the entry and manifest
    # bounds (Codex PR 397 r2/r3: path metadata is unbounded by file size).
    for path in root.rglob("*"):
        if max_entries is not None and len(paths) >= max_entries:
            raise LayerManifestError(f"tree exceeds {max_entries} entries")
        if max_manifest_bytes is not None:
            # Charged as `_encode` will write it: JSON-escaped, quotes included
            # (Codex PR 397 r4: a control character expands sixfold).
            manifest_bytes += manifest_entry_bytes(path.relative_to(root).as_posix())
            if manifest_bytes > max_manifest_bytes:
                raise LayerManifestError(
                    f"tree manifest exceeds {max_manifest_bytes} bytes"
                )
        if max_bytes is not None:
            info = path.lstat()
            if internal_symlinks and stat.S_ISLNK(info.st_mode):
                # A reader following the link reads its target again: charge it.
                target = _link_target(root, path)
                total += target.stat().st_size if target.is_file() else 0
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
            if total > max_bytes:
                raise LayerManifestError(
                    f"tree exceeds {max_bytes} bytes before digesting"
                )
        paths.append(path)
    paths.sort(key=lambda item: item.relative_to(root))
    for path in paths:
        relative = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            entries.append(LayerEntry(path=relative, directory=True))
            continue
        if internal_symlinks and stat.S_ISLNK(mode):
            # Fingerprints only (never a CAS tree): an in-tree file link is digested
            # by its link text; `_link_target` refuses every other link.
            entries.append(_symlink_entry(root, path, relative))
            continue
        if not stat.S_ISREG(mode):
            raise LayerManifestError(f"tree entry is not a regular file: {relative!r}")
        hexdigest, size = sha256_file(path)
        digest = f"sha256:{hexdigest}"
        entries.append(
            LayerEntry(
                path=relative,
                digest=digest,
                size=size,
                mode=EXECUTABLE_MODE if mode & 0o111 else REGULAR_MODE,
            )
        )
    return entries


def tree_resources(entries: Sequence[LayerEntry]) -> dict[str, int]:
    """The resource envelope the manifest records for one tree."""
    files = [entry for entry in entries if not entry.directory]
    return {
        "file_count": len(files),
        "logical_bytes": sum(entry.size or 0 for entry in files),
        "max_file_bytes": max((entry.size or 0 for entry in files), default=0),
    }


def _path(raw: object) -> str:
    """*raw* when it is a canonical relative path, `pathlib`'s bare `.` included; plain
    string work, since every entry of every decode comes through here."""
    if not isinstance(raw, str) or not raw or "\\" in raw:
        raise LayerManifestError("layer path must be a non-empty POSIX path")
    if raw != "." and not _UNSAFE_PARTS.isdisjoint(raw.split("/")):
        raise LayerManifestError(f"unsafe noncanonical layer path: {raw!r}")
    return raw


def _parents(path: str) -> Iterator[str]:
    """Each folder above *path*, nearest first, up to the root `.`."""
    end = path.rfind("/")
    while end != -1:
        yield path[:end]
        end = path.rfind("/", 0, end)
    if path != ".":
        yield "."


def _link_text(raw: object, path: str) -> str:
    """A file link's text: relative and landing inside the tree from *path*."""
    # Review (Codex, PR 1299): a link is not matched to its target's entry here. Every
    # writer takes it from `_link_target`, which proved it lands on a regular file of
    # the tree, and `_encode` still refuses one that leaves. A stored link therefore
    # names a real entry, and a reader is never handed a path outside the tree.
    if not isinstance(raw, str) or not raw or "\0" in raw or raw.startswith("/"):
        raise LayerManifestError(f"layer link must be relative text: {path!r}")
    landing = posixpath.normpath(posixpath.join(posixpath.dirname(path), raw))
    if landing == ".." or landing.startswith("../") or landing == ".":
        raise LayerManifestError(f"layer link leaves the tree: {path!r}")
    return raw


def _mode(raw: object) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw not in _MODE_TO_TEXT:
        raise LayerManifestError("file mode must be portable 0644 or 0755")
    return raw


def _is_size(raw: object) -> bool:
    """Whether *raw* is a file size: a non-negative integer, never a bool."""
    return isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0


def _encode(entries: Sequence[LayerEntry], *, version: int) -> bytes:
    payload: list[dict[str, object]] = []
    seen: set[str] = set()
    files: set[str] = set()
    for entry in sorted(entries, key=lambda item: item.path):
        path = _path(entry.path)
        if path in seen:
            raise LayerManifestError(f"duplicate layer path: {path!r}")
        if any(parent in files for parent in _parents(path)):
            raise LayerManifestError(f"layer path is nested below a file: {path!r}")
        seen.add(path)
        if entry.directory:
            metadata = (entry.digest, entry.size, entry.mode, entry.link)
            if any(value is not None for value in metadata):
                raise LayerManifestError("directory entries cannot carry file metadata")
            payload.append({"dir": True, "path": path})
            continue
        if not isinstance(entry.digest, str) or not _DIGEST.fullmatch(entry.digest):
            raise LayerManifestError(f"invalid digest for layer file {path!r}")
        if not _is_size(entry.size):
            raise LayerManifestError(f"invalid size for layer file {path!r}")
        files.add(path)
        item: dict[str, object] = {
            "digest": entry.digest,
            "path": path,
            "size": entry.size,
        }
        if version >= VERSION:
            item["mode"] = _MODE_TO_TEXT[_mode(entry.mode or REGULAR_MODE)]
        if entry.link is not None:
            if version < LINK_VERSION:
                raise LayerManifestError(f"layer link needs version 4: {path!r}")
            item["link"] = _link_text(entry.link, path)
        payload.append(item)
    return json.dumps(
        {"entries": payload, "version": version},
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


def encode_layer_manifest(entries: Sequence[LayerEntry]) -> bytes:
    """The canonical manifest; version 4 only when an entry is a file link."""
    linked = any(entry.link is not None for entry in entries)
    return _encode(entries, version=LINK_VERSION if linked else VERSION)


_VERSIONS = frozenset({LEGACY_VERSION, VERSION, LINK_VERSION})
_MANIFEST_HEAD = '{"entries":['
_MANIFEST_TAIL = re.compile(r'\],"version":([0-9]+)\}\Z')


def _manifest_items(data: bytes) -> tuple[int, Iterator[Mapping[str, Any]]]:
    """A manifest's version and its entries as parsed JSON objects, read one at a time
    so a caller that only sums them never holds the list."""
    try:
        text = data.decode()
    except UnicodeDecodeError as exc:
        raise LayerManifestError("layer manifest is not UTF-8 JSON") from exc
    tail = _MANIFEST_TAIL.search(text)
    if not text.startswith(_MANIFEST_HEAD) or tail is None:
        raise LayerManifestError("layer manifest is not UTF-8 JSON in canonical form")
    version = int(tail[1])
    if version not in _VERSIONS:
        raise LayerManifestError(f"unsupported layer manifest version {version!r}")
    return version, _items(text, len(_MANIFEST_HEAD), tail.start())


def _items(text: str, at: int, end: int) -> Iterator[Mapping[str, Any]]:
    """The comma-separated JSON objects of *text* from *at* up to *end*."""
    decoder = json.JSONDecoder()
    while at < end:
        try:
            item, at = decoder.raw_decode(text, at)
        except json.JSONDecodeError as exc:
            raise LayerManifestError("layer manifest is not UTF-8 JSON") from exc
        if not isinstance(item, Mapping):
            raise LayerManifestError("layer entry must be an object")
        yield item
        if at < end - 1 and text[at] == ",":
            at += 1
        elif at != end:
            raise LayerManifestError("layer entries must be comma-separated")


def _file_size(item: Mapping[str, Any]) -> int | None:
    """A parsed entry's file size, None for a directory; a file whose size is not a
    non-negative integer raises `LayerManifestError`."""
    if item.get("dir") is True:
        return None
    size = item.get("size")
    if not _is_size(size):
        raise LayerManifestError("invalid size for a layer file")
    return size


def _entry(item: Mapping[str, Any], version: int) -> LayerEntry:
    """One parsed entry, checked against the fields and modes of its *version*."""
    size = _file_size(item)
    directory = size is None
    allowed = {"dir", "path"} if directory else {"digest", "path", "size"}
    if not directory and version >= VERSION:
        allowed.add("mode")
    optional = {"link"} if not directory and version == LINK_VERSION else set()
    if set(item) - optional != allowed:
        raise LayerManifestError("layer entry has unexpected fields")
    mode = None
    if not directory:
        raw_mode = item.get("mode")
        mode = (
            REGULAR_MODE
            if version == LEGACY_VERSION
            else _TEXT_TO_MODE.get(raw_mode)
            if isinstance(raw_mode, str)
            else None
        )
        if mode is None:
            raise LayerManifestError("file mode must be portable 0644 or 0755")
    return LayerEntry(
        path=_path(item.get("path")),
        digest=None if directory else item.get("digest"),
        size=size,
        directory=directory,
        mode=mode,
        link=item.get("link"),
    )


def decode_layer_manifest(data: bytes) -> tuple[LayerEntry, ...]:
    """The validated entries of a canonical manifest; anything else is refused."""
    version, items = _manifest_items(data)
    entries = [_entry(item, version) for item in items]
    if _encode(entries, version=version) != data:
        raise LayerManifestError("layer manifest is not canonically encoded")
    return tuple(entries)


def manifest_logical_bytes(data: bytes) -> int:
    """The file bytes a manifest records, read by the decoder's own parser but summed
    entry by entry, so no entry list is built."""
    _, items = _manifest_items(data)
    # Review finding shown invalid: the path, field and digest checks skipped here never
    # bound a size, which the lane writes from the real file, so a bad entry sizes the
    # disk as its real file would, clamped at the cap; ingest's decode still refuses it.
    return sum(_file_size(item) or 0 for item in items)


async def read_layer_manifest(
    storage: ObjectStorage, digest: str, *, max_bytes: int = MAX_LAYER_MANIFEST_BYTES
) -> bytes:
    """A manifest's verified bytes, transferring at most *max_bytes* plus one."""
    from ge_core.storage_stream import CorruptObject, TooLarge

    data = await storage.get_prefix(digest, max_bytes + 1)
    if len(data) > max_bytes:
        raise TooLarge(f"layer manifest {digest} exceeds {max_bytes} bytes")
    if digest_bytes(data) != digest:
        raise CorruptObject(f"layer manifest does not match digest {digest}")
    return data


async def put_run_tree(storage: ObjectStorage, job_dir: Path) -> StoredObject:
    """Ship a run folder with its links resolved; the left-out paths, if any, are
    named in its `UNSHIPPED_PATHS` so the tree records what it lacks."""
    # This walk stays on the loop like the GCS adapter's own: shipped run trees
    # measure 13 to 47 entries, so a thread hop would cost more than the walk.
    left_out = layered_source(job_dir, resolve_links=True).left_out
    if left_out:
        # Only Harbor and this runner write the folder's root; an agent's binds are its
        # own trial's folders, so nothing an agent makes can sit at this name.
        (job_dir / UNSHIPPED_PATHS).write_text(json.dumps(left_out), encoding="utf-8")
    return await storage.put_dir_layered(job_dir, resolve_links=True)
