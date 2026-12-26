"""Unit tests for pure, local-file, and stored-tree logic in `trial_artifacts`."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import tarfile
from collections.abc import Callable, Generator, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import IO, Any, cast
from uuid import uuid4

import pytest

from ge_api.services import trial_artifacts as ta
from ge_api.services.run_outputs import trial_slice
from ge_cli_core.scrubber import Scrubber, scrub
from ge_core.layer_manifest import LayerEntry, digest_bytes
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject

RAW_SECRET = "ghp_" + "1234567890abcdef" * 2 + "1234"
TENANT_SECRET = "custom-tenant-secret-token-9876543210"


class _RawStream(io.RawIOBase):
    """Raw byte stream that serves *payload* or raises a scripted storage error."""

    def __init__(
        self,
        payload: bytes | Exception,
        *,
        on_eof: Callable[[], None] | None = None,
    ) -> None:
        """Store *payload* (or exception) and optional EOF callback."""
        self._payload = payload
        self._offset = 0
        self._on_eof = on_eof
        self._eof_fired = False

    def readable(self) -> bool:
        """Report readability for `io.BufferedReader`."""
        return True

    def readinto(self, target: Any) -> int:
        """Copy bytes into *target* or raise the scripted exception."""
        if isinstance(self._payload, Exception):
            raise self._payload
        end = min(len(self._payload), self._offset + len(target))
        n = end - self._offset
        target[:n] = self._payload[self._offset : end]
        self._offset = end
        if n == 0 and self._on_eof is not None and not self._eof_fired:
            self._eof_fired = True
            self._on_eof()
        return n


class _MemoryStore:
    """In-memory `ObjectStorage` double supporting byte payloads and fault injection."""

    def __init__(self, blobs: dict[str, bytes | Exception]) -> None:
        """Seed digest -> bytes or exception map."""
        self.blobs = dict(blobs)
        self.opened: list[tuple[str, int | None]] = []
        self.eof_digests: list[str] = []

    def open_reader(
        self,
        digest: str,
        *,
        expected_size: int | None = None,
        chunk_bytes: int | None = None,
    ) -> io.RawIOBase:
        """Return a raw stream for *digest* and record the open."""
        del expected_size
        self.opened.append((digest, chunk_bytes))
        if digest not in self.blobs:
            return _RawStream(FileNotFoundError(digest))
        return _RawStream(
            self.blobs[digest],
            on_eof=lambda: self.eof_digests.append(digest),
        )

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """Return inclusive byte slice `[start, end]` or raise the scripted error."""
        if digest not in self.blobs:
            raise FileNotFoundError(digest)
        item = self.blobs[digest]
        if isinstance(item, Exception):
            raise item
        return item[start : end + 1]


def _write_private(path: Path, data: bytes) -> Path:
    """Create parents, write *data*, and lock *path* to `0o600` for `_safe_file`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def _build_tar(
    members: list[tuple[str, bytes, str]],
    *,
    gzipped: bool = False,
) -> bytes:
    """Build tar/tar.gz bytes from `(name, payload, kind)` tuples."""

    def _populate(archive: tarfile.TarFile) -> None:
        """Write every `(name, payload, kind)` member into *archive*."""
        for name, payload, kind in members:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.size = 0
                archive.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "target"
                info.size = 0
                archive.addfile(info)
            else:
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))

    buf = io.BytesIO()
    if gzipped:
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            _populate(archive)
    else:
        with tarfile.open(fileobj=buf, mode="w") as archive:
            _populate(archive)
    return buf.getvalue()


def _stored_resolved(
    trial_rel: str,
    files: dict[str, bytes | Exception],
    *,
    scrubber: Callable[[str], str] = scrub,
    dirs: tuple[str, ...] = (),
    sizes: dict[str, int] | None = None,
    select: Callable[[LayerEntry], bool] | None = None,
) -> tuple[ta.ResolvedTrialArtifacts, _MemoryStore]:
    """Build a stored `ResolvedTrialArtifacts` backed by `_MemoryStore`."""
    blobs: dict[str, bytes | Exception] = {}
    entries: dict[str, LayerEntry] = {}
    for rel, content in files.items():
        if isinstance(content, bytes):
            digest = digest_bytes(content)
            size = (sizes or {}).get(rel, len(content))
        else:
            digest = digest_bytes(rel.encode("utf-8"))
            size = (sizes or {}).get(rel, 16)
        blobs[digest] = content
        entries[rel] = LayerEntry(path=rel, digest=digest, size=size)
    for rel_dir in dirs:
        entries[rel_dir] = LayerEntry(
            path=rel_dir, digest=None, size=None, directory=True
        )
    store = _MemoryStore(blobs)
    trial = PurePosixPath(trial_rel)
    tree = ta.StoredTree(
        storage=cast(ObjectStorage, store), entries=entries, select=select
    )
    resolved = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=trial,
        job_dir=trial.parent,
        agent_name="agent",
        tree=tree,
        scrubber=scrubber,
    )
    return resolved, store


def _archive_entry(
    resolved: ta.ResolvedTrialArtifacts,
    filename: str = "out.tar.gz",
) -> ta._Entry:
    """Build an `output-archive` `_Entry` under `artifacts/` for *resolved*."""
    return ta._Entry(
        name=f"artifacts/{filename}",
        kind="output-archive",
        root=resolved.trial_dir,
        segments=("artifacts",),
        filename=filename,
        tree=resolved.tree,
    )


# -- Cluster 1: stream/file wrappers, outage guard, and low-level reads --------


def test_outage_guard_maps_corrupt_and_store_errors_preserving_not_found() -> None:
    """`_OutageGuard` keeps `FileNotFoundError`, maps corrupt and store faults."""
    buf = bytearray(8)
    with pytest.raises(FileNotFoundError):
        ta._OutageGuard(
            cast(IO[bytes], _RawStream(FileNotFoundError("gone")))
        ).readinto(buf)
    with pytest.raises(ta._CorruptStoredFile, match="bad digest"):
        ta._OutageGuard(
            cast(IO[bytes], _RawStream(CorruptObject("bad digest")))
        ).readinto(buf)
    with pytest.raises(ta.LaneOutputUnavailable):
        ta._OutageGuard(cast(IO[bytes], _RawStream(RuntimeError("gcs 503")))).readinto(
            buf
        )


def test_stored_file_read_tail_and_head_bounds_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_StoredFile` ranges tails past cap, strips partial UTF-8, and skips 0-head."""
    monkeypatch.setattr(ta, "MAX_ARTIFACT_BYTES", 5)
    # Leading 2-byte UTF-8 char 'é' (0xC3 0xA9) split so last 5 bytes start on 0xA9.
    payload = b"ab\xc3\xa9wxyz"
    digest = digest_bytes(payload)
    store = _MemoryStore({digest: payload})
    sf = ta._StoredFile(
        cast(ObjectStorage, store),
        LayerEntry(path="a.txt", digest=digest, size=len(payload)),
    )
    tail, truncated = sf.read_tail()
    assert truncated is True
    assert tail == b"wxyz"

    # Under-cap tail reads exact bytes without truncation.
    small = b"hello"
    s_dig = digest_bytes(small)
    store.blobs[s_dig] = small
    sf_small = ta._StoredFile(
        cast(ObjectStorage, store),
        LayerEntry(path="s.txt", digest=s_dig, size=len(small)),
    )
    assert sf_small.read_tail() == (b"hello", False)

    # Zero-byte head does not open the store; positive head opens bounded chunk.
    empty_dig = digest_bytes(b"")
    store.blobs[empty_dig] = b""
    sf_empty = ta._StoredFile(
        cast(ObjectStorage, store),
        LayerEntry(path="e.txt", digest=empty_dig, size=0),
    )
    store.opened.clear()
    assert sf_empty.head(16) == b""
    assert store.opened == []
    assert sf_small.head(3) == b"hel"
    assert store.opened[-1] == (s_dig, 3)

    # Range errors: FileNotFoundError stays FileNotFoundError; others -> outage.
    missing_sf = ta._StoredFile(
        cast(ObjectStorage, store),
        LayerEntry(path="m.txt", digest="sha256:" + "0" * 64, size=20),
    )
    with pytest.raises(FileNotFoundError):
        missing_sf.read_tail()

    err_dig = "sha256:" + "1" * 64
    store.blobs[err_dig] = RuntimeError("timeout")
    err_sf = ta._StoredFile(
        cast(ObjectStorage, store),
        LayerEntry(path="x.txt", digest=err_dig, size=20),
    )
    with pytest.raises(ta.LaneOutputUnavailable):
        err_sf.read_tail()


def test_drop_partial_prefix_and_local_read_refuse_truncated_or_changed_file(
    tmp_path: Path,
) -> None:
    """`_drop_partial_prefix` keeps 4+ continuation bytes; `_read_exact` checks size."""
    assert ta._drop_partial_prefix(b"\x80\x81\x82\x83rest") == b"\x80\x81\x82\x83rest"
    assert ta._drop_partial_prefix(b"\x80\x81ok") == b"ok"

    path = _write_private(tmp_path / "f.txt", b"abcdef")
    fd = os.open(path, ta._file_flags())
    try:
        stale_stat = os.fstat(fd)
        # Grow file in place so pread reads stale size and fstat catches the drift.
        with path.open("r+b") as handle:
            handle.write(b"abcdef1234")
        assert ta._read_exact(fd, stale_stat) is None
        # Truncate file after stat so fstat size check and `_read_tail` fail closed.
        path.write_bytes(b"ab")
        path.chmod(0o600)
        assert ta._read_exact(fd, stale_stat) is None
        tail, truncated = ta._read_tail(fd, stale_stat)
        assert tail is None and truncated is False
    finally:
        os.close(fd)


def test_stored_run_file_returns_entry_only_for_unmasked_stored_tree(
    tmp_path: Path,
) -> None:
    """`stored_run_file` resolves stored entries and returns None on local/masked."""
    local = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path / "trial-1",
        job_dir=tmp_path,
        agent_name="agent",
    )
    assert ta.stored_run_file(local, "trial-1/out.txt") is None

    resolved, _ = _stored_resolved(
        "job-1/trial-1",
        {
            "job-1/trial-1/ok.txt": b"hi",
            f"job-1/trial-1/{TENANT_SECRET}.txt": b"hidden",
        },
        scrubber=Scrubber([TENANT_SECRET]),
    )
    found = ta.stored_run_file(resolved, "trial-1/ok.txt")
    assert found is not None and found.path == "job-1/trial-1/ok.txt"
    assert ta.stored_run_file(resolved, f"trial-1/{TENANT_SECRET}.txt") is None


# -- Cluster 2: output catalog, archive scanning, member reads & downloads -----


def test_output_catalog_refuses_oversized_corrupt_or_malformed_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_output_catalog` returns `[]` on oversized, unreadable, bad-JSON, or dict."""
    manifest_path = "job-1/trial-1/artifacts/manifest.json"
    valid_manifest = json.dumps(
        [{"status": "ok", "type": "file", "destination": "artifacts/a.txt"}]
    ).encode()
    valid, _ = _stored_resolved(
        "job-1/trial-1",
        {manifest_path: valid_manifest, "job-1/trial-1/artifacts/a.txt": b"hi"},
    )
    assert [e.name for e in ta._output_catalog(valid)] == ["artifacts/a.txt"]

    monkeypatch.setattr(ta, "MAX_OUTPUT_MANIFEST_BYTES", 32)
    assert ta._output_catalog(valid) == []

    bad_json, _ = _stored_resolved("job-1/trial-1", {manifest_path: b"{not json"})
    assert ta._output_catalog(bad_json) == []

    not_list, _ = _stored_resolved("job-1/trial-1", {manifest_path: b'{"a": 1}'})
    assert ta._output_catalog(not_list) == []

    # Non-dict manifest entries are ignored by `_output_declaration`.
    mixed, _ = _stored_resolved("job-1/trial-1", {manifest_path: b'[123, "bad"]'})
    assert ta._output_catalog(mixed) == []

    corrupt, _ = _stored_resolved(
        "job-1/trial-1", {manifest_path: CorruptObject("bad manifest")}
    )
    assert ta._output_catalog(corrupt) == []


def test_safe_member_name_rejects_traversal_absolute_and_non_normalized_paths() -> None:
    """`_safe_member_name` allows clean relative paths and refuses traversal."""
    assert ta._safe_member_name("dir/file.txt") is True
    for bad in ("", "/etc/passwd", "../secret.txt", "./a.txt", "a//b.txt", "a/../b"):
        assert ta._safe_member_name(bad) is False


def test_scan_archive_enforces_caps_dedup_safety_and_eof_digest_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_scan_archive` drops unsafe names, never reads nested ones, enforces caps."""
    tar_bytes = _build_tar(
        [
            ("subdir", b"", "dir"),
            ("escape-link", b"", "symlink"),
            ("../escape.txt", b"no", "file"),
            ("/abs.txt", b"no", "file"),
            ("inner.tar.gz", b"nested", "file"),
            ("good/report.txt", b"hello-world", "file"),
        ],
        gzipped=True,
    )
    arch_path = "job-1/trial-1/artifacts/out.tar.gz"
    resolved, store = _stored_resolved("job-1/trial-1", {arch_path: tar_bytes})
    entry = _archive_entry(resolved)
    scanned = ta._scan_archive(entry, wanted="good/report.txt")
    assert scanned is not None
    members, payload = scanned
    assert [(m.name, m.downloadable) for m in members] == [
        ("inner.tar.gz", False),
        ("good/report.txt", True),
    ]
    assert payload == b"hello-world"
    nested = ta._scan_archive(entry, wanted="inner.tar.gz")
    assert nested is not None and nested[1] is None
    assert digest_bytes(tar_bytes) in store.eof_digests

    # Uncompressed tar with trailing padding forces the explicit EOF digest drain.
    padded_tar = _build_tar([("a.txt", b"hi", "file")]) + (b"\x00" * 32768)
    padded_res, padded_store = _stored_resolved(
        "job-1/trial-1", {arch_path: padded_tar}
    )
    assert ta._scan_archive(_archive_entry(padded_res)) is not None
    assert digest_bytes(padded_tar) in padded_store.eof_digests

    # Duplicate member names refuse the whole archive.
    dup_bytes = _build_tar([("a.txt", b"1", "file"), ("a.txt", b"2", "file")])
    dup_res, _ = _stored_resolved("job-1/trial-1", {arch_path: dup_bytes})
    assert ta._scan_archive(_archive_entry(dup_res)) is None

    # Corrupt tar refuses cleanly.
    bad_res, _ = _stored_resolved("job-1/trial-1", {arch_path: b"not-a-tar"})
    assert ta._scan_archive(_archive_entry(bad_res)) is None

    # Expanded-bytes bomb (> MAX_OUTPUT_EXPANDED_BYTES) refuses archive.
    with monkeypatch.context() as mp:
        mp.setattr(ta, "MAX_OUTPUT_EXPANDED_BYTES", 5)
        assert ta._scan_archive(entry) is None


def test_output_member_read_scrubbed_head_and_downloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archive preview rejects binaries, trims split redactions, scrubs downloads."""
    monkeypatch.setattr(ta, "MAX_ARTIFACT_BYTES", 20)
    scrubber = Scrubber([TENANT_SECRET])

    # Split `[redacted:...` marker and partial `[` prefix are trimmed cleanly.
    prefix_cut = ta._scrubbed_output_head(f"12345{TENANT_SECRET}".encode(), scrubber)
    assert "[redacted:" not in prefix_cut
    assert prefix_cut == "12345"
    bracket_cut = ta._scrubbed_output_head(b"1234567890123456789[redacted:x]", scrubber)
    assert bracket_cut == "1234567890123456789"

    tar_bytes = _build_tar(
        [
            ("notes.txt", f"alpha {TENANT_SECRET} trailing padding".encode(), "file"),
            ("img.png", b"\x89PNG" + TENANT_SECRET.encode(), "file"),
            (f"{TENANT_SECRET}.txt", b"masked-name", "file"),
        ]
    )
    manifest = json.dumps(
        [
            {"status": "ok", "type": "file", "destination": "artifacts/out.tar"},
            {"status": "ok", "type": "file", "destination": "artifacts/text.txt"},
            {"status": "ok", "type": "file", "destination": "artifacts/bin.png"},
        ]
    ).encode()
    resolved, _ = _stored_resolved(
        "job-1/trial-1",
        {
            "job-1/trial-1/artifacts/manifest.json": manifest,
            "job-1/trial-1/artifacts/out.tar": tar_bytes,
            "job-1/trial-1/artifacts/text.txt": f"txt {TENANT_SECRET}".encode(),
            "job-1/trial-1/artifacts/bin.png": b"\x89PNG" + TENANT_SECRET.encode(),
        },
        scrubber=scrubber,
    )

    # Preview reads and scrubs text member, flags truncation, refuses binary/masked.
    preview = ta.read_output_member(resolved, "artifacts/out.tar", "notes.txt")
    assert preview is not None
    assert preview.truncated is True
    assert TENANT_SECRET not in preview.text
    assert ta.read_output_member(resolved, "artifacts/out.tar", "img.png") is None
    assert (
        ta.read_output_member(resolved, "artifacts/out.tar", f"{TENANT_SECRET}.txt")
        is None
    )

    # Archive member downloads mark a secret in text and fill it in a binary.
    dl_text = ta.open_output_member_download(resolved, "artifacts/out.tar", "notes.txt")
    assert dl_text is not None
    text_out = b"".join(cast(list[bytes], list(dl_text.chunks)))
    assert re.fullmatch(rb"alpha \[redacted:[^]]+\] trailing padding", text_out)

    dl_bin = ta.open_output_member_download(resolved, "artifacts/out.tar", "img.png")
    assert dl_bin is not None
    bin_out = b"".join(cast(list[bytes], list(dl_bin.chunks)))
    assert bin_out == b"\x89PNG" + b"*" * len(TENANT_SECRET)

    for archive, member in (
        ("artifacts/missing.tar", "x"),
        ("artifacts/out.tar", "missing.txt"),
        ("artifacts/out.tar", f"{TENANT_SECRET}.txt"),
    ):
        assert ta.open_output_member_download(resolved, archive, member) is None

    # Masked artifact name is refused by `_servable_entry` / `open_artifact_download`.
    assert ta._servable_entry(resolved, f"artifacts/{TENANT_SECRET}.txt") is None
    assert ta.open_artifact_download(resolved, "artifacts/missing.txt") is None
    art_txt = ta.open_artifact_download(resolved, "artifacts/text.txt")
    assert art_txt is not None
    assert TENANT_SECRET.encode() not in b"".join(
        cast(list[bytes], list(art_txt.chunks))
    )
    art_bin = ta.open_artifact_download(resolved, "artifacts/bin.png")
    assert art_bin is not None
    assert b"".join(cast(list[bytes], list(art_bin.chunks))) == bin_out


def _output_manifest(names: Iterable[str], kind: str = "file") -> list[dict[str, str]]:
    """The manifest rows that declare *names* as collected outputs."""
    return [
        {"status": "ok", "type": kind, "destination": f"artifacts/{name}"}
        for name in names
    ]


def _outputs(
    root: Path | None, files: dict[str, bytes], scrubber: Callable[[str], str] = scrub
) -> ta.ResolvedTrialArtifacts:
    """A trial that collected *files*, on this host under *root* or in a store."""
    manifest = json.dumps(_output_manifest(files)).encode()
    files = {f"artifacts/{name}": data for name, data in files.items()}
    files["artifacts/manifest.json"] = manifest
    if root is None:
        stored = {f"job-1/trial-1/{name}": data for name, data in files.items()}
        return _stored_resolved("job-1/trial-1", stored, scrubber=scrubber)[0]
    for name, data in files.items():
        _write_private(root / "trial-1" / name, data)
    return ta.ResolvedTrialArtifacts(
        uuid4(), root / "trial-1", root, "agent", scrubber=scrubber
    )


def _body(download: ta.ArtifactDownload | None) -> bytes:
    """The bytes a served download sends."""
    assert download is not None
    return b"".join(cast(list[bytes], list(download.chunks)))


def test_outputs_name_what_they_will_not_serve() -> None:
    """A nested archive and an unreadable one are named and never served."""
    tar_bytes = _build_tar(
        [
            ("ok.txt", b"small", "file"),
            ("inner.tar.gz", b"z", "file"),
            ("../escape.txt", b"no", "file"),
        ]
    )
    resolved = _outputs(None, {"out.tar": tar_bytes, "broken.tar": b"not-a-tar"})

    rows = {row.name: row for row in ta.list_artifacts(resolved)}
    assert {name: (row.downloadable, row.size_bytes) for name, row in rows.items()} == {
        "artifacts/out.tar": (True, len(tar_bytes)),
        "artifacts/broken.tar": (False, 9),
    }
    listed = rows["artifacts/out.tar"].members
    assert [(row.name, row.downloadable, row.previewable) for row in listed] == [
        ("ok.txt", True, True),
        ("inner.tar.gz", False, False),
    ]
    for archive, member in (
        ("artifacts/out.tar", "inner.tar.gz"),
        ("artifacts/out.tar", "../escape.txt"),
        ("artifacts/broken.tar", "ok.txt"),
    ):
        assert ta.open_output_member_download(resolved, archive, member) is None
    for name in rows:
        assert ta.open_artifact_download(resolved, name) is None


def test_outputs_leave_out_a_link_out_of_the_run(tmp_path: Path) -> None:
    """A declared link to a file outside the run gets no row and no download."""
    resolved = _outputs(tmp_path, {"kept.bin": b"\x00", "link": b""})
    link = tmp_path / "trial-1/artifacts/link"
    link.unlink()
    link.symlink_to(_write_private(tmp_path / "outside", b"\x00"))

    assert [row.name for row in ta.list_artifacts(resolved)] == ["artifacts/kept.bin"]
    assert ta.open_artifact_download(resolved, "artifacts/link") is None


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "local"])
def test_outputs_of_any_size_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    """Past the preview bound and the trace bound every output, loose or in an archive,
    downloads masked; only its preview is refused."""
    monkeypatch.setattr(ta, "MAX_OUTPUT_PREVIEW_BYTES", 8)
    secret = TENANT_SECRET.encode()
    files = {
        # A suffix that says nothing: the head says it is text.
        "large.data": b"report " + secret + b"\n",
        "large.bin": b"\x00" + secret,
        "large.dat": b"\x1f\x8b" + secret,
    }
    members = [(name, data, "file") for name, data in files.items()]
    out = _build_tar([*members, ("small.log", b"ok\n", "file")])
    monkeypatch.setattr(ta, "MAX_SOURCE_BYTES", len(out) - 1)
    resolved = _outputs(
        None if stored else tmp_path,
        {**files, "small.log": b"ok\n", "out.tar": out},
        Scrubber([TENANT_SECRET]),
    )

    rows = {row.name: row for row in ta.list_artifacts(resolved)}
    served = {
        name: (row.downloadable, row.previewable)
        for name, row in rows.items()
        if row.kind == "output-file"
    }
    assert served == {
        "artifacts/large.data": (True, False),
        "artifacts/large.bin": (True, False),
        "artifacts/large.dat": (True, False),
        "artifacts/small.log": (True, True),
    }
    assert {
        f"artifacts/{row.name}": (row.downloadable, row.previewable)
        for row in rows["artifacts/out.tar"].members
    } == served

    masked = b"*" * len(secret)
    marker = Scrubber([TENANT_SECRET])(TENANT_SECRET).encode()
    for name, body in {
        "large.data": b"report " + marker + b"\n",
        "large.bin": b"\x00" + masked,
        "large.dat": b"\x1f\x8b" + masked,
    }.items():
        output = ta.open_artifact_download(resolved, f"artifacts/{name}")
        assert output is not None
        assert (output.name, output.kind) == (f"artifacts/{name}", "output-file")
        assert _body(output) == body
        assert ta.read_artifact(resolved, f"artifacts/{name}") is None
        member = ta.open_output_member_download(resolved, "artifacts/out.tar", name)
        assert member is not None
        assert (member.name, member.kind) == (name, "output-member")
        assert _body(member) == body
        assert ta.read_output_member(resolved, "artifacts/out.tar", name) is None


@pytest.mark.parametrize("member", [False, True], ids=["loose", "member"])
def test_a_large_output_is_masked_as_it_is_read(member: bool) -> None:
    """Values the reads split are masked, no byte of a binary moves, and the first bytes
    leave before the stored file was read to its end."""
    read, head = ta._DOWNLOAD_READ_BYTES, ta._SNIFF_BYTES
    secret = TENANT_SECRET.encode()
    expected = bytearray(b"\x00\xff\n" * (read * 3 // 4))
    for edge in (head, read, head + read, 2 * read):
        expected[edge - 9 : edge - 9 + len(secret)] = b"*" * len(secret)
    body = bytes(expected).replace(b"*" * len(secret), secret)
    data = _build_tar([("core.bin", body, "file")]) if member else body
    name = "out.tar" if member else "core.bin"
    resolved = _outputs(None, {name: data}, Scrubber([TENANT_SECRET]))
    assert resolved.tree is not None
    store = cast(_MemoryStore, resolved.tree.storage)

    download = (
        ta.open_output_member_download(resolved, "artifacts/out.tar", "core.bin")
        if member
        else ta.open_artifact_download(resolved, "artifacts/core.bin")
    )
    assert download is not None
    first = next(download.chunks)
    assert digest_bytes(data) not in store.eof_digests
    assert cast(bytes, first) + _body(download) == bytes(expected)
    assert digest_bytes(data) in store.eof_digests


@pytest.mark.parametrize("member", [False, True], ids=["loose", "member"])
def test_a_text_output_keeps_its_bytes_that_are_not_text(member: bool) -> None:
    """A script with a binary payload past its head changes only where it is masked."""
    secret = TENANT_SECRET.encode()
    script = b"#!/bin/sh\n" * 1000
    body = script + secret + b"\n\xff\x00\xfe\xc3"
    files = {"run.sh": body, "out.tar": _build_tar([("run.sh", body, "file")])}
    resolved = _outputs(None, files, Scrubber([TENANT_SECRET]))

    download = (
        ta.open_output_member_download(resolved, "artifacts/out.tar", "run.sh")
        if member
        else ta.open_artifact_download(resolved, "artifacts/run.sh")
    )

    served = _body(download)
    assert served.startswith(script + b"[redacted:")
    assert served.endswith(b"]\n\xff\x00\xfe\xc3")


def test_a_member_of_an_archive_that_fails_later_breaks_off() -> None:
    """The wanted file leaves first; a repeated name, a cut tail or a bad digest found
    after it is an error, never a quiet end."""
    # Past one read, so the first file has left before the archive's end is reached.
    rest = b"1" * (2 * ta._DOWNLOAD_READ_BYTES)
    tail = [("b.txt", rest, "file"), ("b.txt", b"2", "file")]
    whole = _build_tar([("a.bin", b"\x00a", "file"), tail[0]])
    archives = {
        "repeated.tar": _build_tar([("a.bin", b"\x00a", "file"), *tail]),
        "cut.tar": whole[: len(rest)],
        "corrupt.tar": whole,
    }
    resolved = _outputs(None, archives)
    assert resolved.tree is not None
    store = cast(_MemoryStore, resolved.tree.storage)

    def bad_digest() -> None:
        """Fail as the store does once an object's bytes miss its digest."""
        raise CorruptObject("bad digest")

    open_reader = store.open_reader

    def corrupting(digest: str, **options: Any) -> io.RawIOBase:
        """The stored object, whose digest fails at its end for `corrupt.tar`."""
        if digest == digest_bytes(whole):
            return _RawStream(whole, on_eof=bad_digest)
        return open_reader(digest, **options)

    store.open_reader = corrupting  # type: ignore[method-assign]
    for name in archives:
        archive = f"artifacts/{name}"
        download = ta.open_output_member_download(resolved, archive, "a.bin")
        assert download is not None, name
        with pytest.raises((OSError, tarfile.TarError)):
            list(download.chunks)


def test_a_closed_output_download_leaves_no_file_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closed before or after its first chunk, or refused, each closes its file."""
    body = b"\x00\n" * ta._DOWNLOAD_READ_BYTES
    tar_bytes = _build_tar([("core.bin", body, "file")])
    resolved = _outputs(tmp_path, {"core.bin": body, "out.tar": tar_bytes})
    opened: list[Any] = []
    open_entry = ta._open_entry

    def recording(entry: ta._Entry) -> Any:
        """Open *entry* as usual and keep the file, if it has one."""
        file = open_entry(entry)
        if file is not None:
            opened.append(file)
        return file

    monkeypatch.setattr(ta, "_open_entry", recording)
    for started in (False, True):
        for download in (
            ta.open_artifact_download(resolved, "artifacts/core.bin"),
            ta.open_output_member_download(resolved, "artifacts/out.tar", "core.bin"),
            ta.open_run_folder_archive(resolved),
        ):
            assert download is not None
            if started:
                next(download.chunks)
            cast(Generator[bytes, None, None], download.chunks).close()
    assert ta.open_output_member_download(resolved, "artifacts/out.tar", "no") is None
    assert opened and [file.descriptor for file in opened] == [-1] * len(opened)


def test_a_trials_slice_takes_its_outputs_at_any_size() -> None:
    """The stored view bounds a trace, never an output, and holds one trial."""
    job = uuid4()
    select = trial_slice(job, "trial", trace_file_cap=10)

    def taken(path: str, size: int) -> bool:
        """Whether the view holds a file of *size* at *path* under the job."""
        return select(LayerEntry(path=f"jobs/{job}/{path}", digest="d", size=size))

    assert taken("trial/artifacts/core.bin", 11)
    assert taken("trial/agent/trace.json", 10)
    assert not taken("trial/agent/trace.json", 11)
    assert not taken("other/artifacts/core.bin", 1)


def test_a_run_folder_lists_what_its_route_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored binary lists as downloadable up to the read cap its route applies."""
    monkeypatch.setattr(ta, "MAX_SOURCE_BYTES", 8)
    monkeypatch.setattr(ta, "MAX_OUTPUT_PREVIEW_BYTES", 4)
    resolved, _ = _stored_resolved(
        "job-1/trial-1",
        {
            "job-1/trial-1/in.png": b"\x89PNG\x00\x00",
            "job-1/trial-1/over.png": b"x" * 9,
        },
    )

    rows = {row.path: row.downloadable for row in ta.list_run_files(resolved).files}

    assert rows == {"trial-1/in.png": True, "trial-1/over.png": False}
    assert _body(ta.open_run_file_download(resolved, "trial-1/in.png")) == (
        b"\x89PNG\x00\x00"
    )
    assert ta.open_run_file_download(resolved, "trial-1/over.png") is None


def test_a_lookup_by_name_reads_no_other_large_output() -> None:
    """Only the file asked for is read, each read a storage call."""
    files = {
        "large.data": b"first large report\n",
        "other.data": b"second large report\n",
        "small.log": b"ok\n",
        "set.tar": _build_tar([("m.txt", b"hi", "file")]),
    }
    records = [
        {"status": "ok", "type": "file", "destination": f"artifacts/{name}"}
        for name in files
    ]
    files["manifest.json"] = json.dumps(records).encode()
    resolved, store = _stored_resolved(
        "job-1/trial-1",
        {f"job-1/trial-1/artifacts/{n}": data for n, data in files.items()},
    )
    first = digest_bytes(files["large.data"])
    large = {first, digest_bytes(files["other.data"])}

    def large_reads(lookup: Callable[[], object]) -> set[str]:
        """The large outputs *lookup* reads; it must find what it asks for."""
        store.opened.clear()
        assert lookup() is not None
        return large & {digest for digest, _ in store.opened}

    name = "artifacts/small.log"
    assert large_reads(lambda: ta.read_artifact(resolved, name)) == set()
    assert large_reads(lambda: ta.open_artifact_download(resolved, name)) == set()
    assert (
        large_reads(
            lambda: ta.read_output_member(resolved, "artifacts/set.tar", "m.txt")
        )
        == set()
    )
    assert large_reads(
        lambda: ta.open_artifact_download(resolved, "artifacts/large.data")
    ) == {first}


# -- Cluster 3: live control, agent file, and local/stored reward details ------


def test_read_live_control_and_read_agent_file_enforce_tree_caps_and_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`read_live_control` enforces stored cap; `read_agent_file` reads local/stored."""
    trial_dir = tmp_path / "trial-1"
    _write_private(trial_dir / "agent" / "log.txt", b"agent-log")
    secret_out = _write_private(tmp_path / "outside.txt", b"nope")
    os.symlink(secret_out, trial_dir / "agent" / "link.txt")
    local = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=tmp_path, agent_name="agent"
    )
    assert ta.read_live_control(local, "meta.json") is None
    assert ta.read_agent_file(local, "log.txt") == b"agent-log"
    assert ta.read_agent_file(local, "missing.txt") is None
    assert ta.read_agent_file(local, "link.txt") is None

    resolved, _ = _stored_resolved(
        "job-1/trial-1",
        {
            f"job-1/trial-1/{ta.LIVE_DIR}/meta.json": b'{"ok":1}',
            "job-1/trial-1/agent/log.txt": b"stored-agent-log",
        },
    )
    assert ta.read_live_control(resolved, "meta.json") == b'{"ok":1}'
    assert ta.read_agent_file(resolved, "log.txt") == b"stored-agent-log"
    monkeypatch.setitem(ta.LIVE_CONTROL_CAPS, "meta.json", 4)
    assert ta.read_live_control(resolved, "meta.json") is None


def test_stored_and_local_reward_details_merge_scrub_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reward detail readers merge root+steps, scrub secrets, and refuse bad trees."""
    root_doc = json.dumps({"accuracy": {"score": 1.0, "note": RAW_SECRET}}).encode()
    step_doc = json.dumps({"quality": {"score": 0.5}}).encode()
    resolved, _ = _stored_resolved(
        "job-1/trial-1",
        {
            "job-1/trial-1/verifier/reward-details.json": root_doc,
            "job-1/trial-1/steps/s1/verifier/reward-details.json": step_doc,
        },
    )
    merged = ta.read_retained_reward_details(resolved)
    assert merged is not None
    assert "accuracy" in merged and "s1/quality" in merged
    assert RAW_SECRET not in json.dumps(merged)

    # Validation failure returns None.
    assert ta.read_retained_reward_details(resolved, validate=lambda: False) is None

    # Optional root absent still returns step details.
    step_only, _ = _stored_resolved(
        "job-1/trial-1",
        {"job-1/trial-1/steps/s1/verifier/reward-details.json": step_doc},
    )
    assert ta.read_retained_reward_details(step_only) == {"s1/quality": {"score": 0.5}}

    # Missing step reward-details fails closed even when root details exist.
    missing_step, _ = _stored_resolved(
        "job-1/trial-1",
        {
            "job-1/trial-1/verifier/reward-details.json": root_doc,
            "job-1/trial-1/steps/s1/agent/log.txt": b"x",
        },
    )
    assert ta.read_retained_reward_details(missing_step) is None

    # Non-dict JSON in stored reward details is rejected.
    non_dict, _ = _stored_resolved(
        "job-1/trial-1",
        {"job-1/trial-1/verifier/reward-details.json": b"[1, 2]"},
    )
    assert ta.read_retained_reward_details(non_dict) is None

    # Budget exceeded returns None.
    with monkeypatch.context() as mp:
        mp.setattr(ta, "MAX_ARTIFACT_BYTES", 8)
        assert ta.read_retained_reward_details(step_only) is None

    # Local tree: missing root ok; non-dir step, non-dict JSON, validate=False -> None.
    trial_dir = tmp_path / "trial-local"
    _write_private(trial_dir / "steps/s1/verifier/reward-details.json", step_doc)
    local = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=tmp_path, agent_name="agent"
    )
    assert ta.read_retained_reward_details(local) == {"s1/quality": {"score": 0.5}}
    assert ta.read_retained_reward_details(local, validate=lambda: False) is None
    _write_private(trial_dir / "steps/not-a-dir.txt", b"x")
    assert ta.read_retained_reward_details(local) is None
    (trial_dir / "steps/not-a-dir.txt").unlink()
    _write_private(trial_dir / "verifier/reward-details.json", b"[1]")
    assert ta.read_retained_reward_details(local) is None


# -- Cluster 4: run-directory listing, downloads & streaming tar.gz packing ----


def test_run_directory_isolates_trial_rejects_symlinks_and_includes_harbor_log(
    tmp_path: Path,
) -> None:
    """`_run_directory` hides sibling trials, refuses symlinks, adds `harbor.log`."""
    job_dir = tmp_path / "job-1"
    trial_dir = job_dir / "trial-1"
    _write_private(job_dir / "harbor.log", b"job-log")
    _write_private(job_dir / "sibling-trial" / "secret.txt", b"sibling")
    _write_private(trial_dir / "sub" / "a.txt", b"inside")
    outside = tmp_path / "outside-dir"
    _write_private(outside / "escaped.txt", b"leak")
    os.symlink(outside, trial_dir / "linked")

    resolved = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=job_dir, agent_name="agent"
    )
    root_entries, root_children, root_cut = ta._run_directory(resolved, "")
    assert [e.name for e, _ in root_entries] == ["harbor.log"]
    assert root_children == ["trial-1"]
    assert root_cut is False

    sub_entries, sub_children, _ = ta._run_directory(resolved, "trial-1")
    assert sub_entries == []
    assert sub_children == ["trial-1/sub"]

    # Sibling trial prefix, missing dir, and symlinked directories are refused.
    assert ta._run_directory(resolved, "sibling-trial") == ([], [], False)
    assert ta._run_directory(resolved, "trial-1/no-such-dir") == ([], [], False)
    assert ta._run_directory(resolved, "trial-1/linked") == ([], [], False)

    # Local `list_run_files` and `run_file_pages` serve scoped dir and skip dotfiles.
    _write_private(trial_dir / ".hidden", b"dot")
    local_pages = ta.run_file_pages(resolved)
    listed = local_pages("trial-1")
    assert listed.directories == ["trial-1/sub"]
    assert all(".hidden" not in row.path for row in listed.files)

    # Fallback `harbor.log` from `job_dir` when `trial_dir.parent` lacks it.
    alt_job = tmp_path / "alt-job"
    nested_parent = alt_job / "inner"
    nested_trial = nested_parent / "trial-2"
    _write_private(alt_job / "harbor.log", b"outer-log")
    _write_private(nested_trial / "ok.txt", b"ok")
    nested_res = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=nested_trial,
        job_dir=alt_job,
        agent_name="agent",
    )
    n_entries, _, _ = ta._run_directory(nested_res, "")
    assert [e.name for e, _ in n_entries] == ["harbor.log"]

    # Stored `list_run_files` delegates to `_stored_listing`.
    stored_res, _ = _stored_resolved("job-1/trial-1", {"job-1/trial-1/a.txt": b"x"})
    assert [f.path for f in ta.list_run_files(stored_res, "trial-1").files] == [
        "trial-1/a.txt"
    ]


def test_scoped_stored_listing_build_logs_and_manifest_run_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored listings isolate sibling trials, scope cuts, and filter `build_logs`."""
    scrubber = Scrubber([TENANT_SECRET])
    resolved, _ = _stored_resolved(
        "job-1/trial-1",
        {
            "harbor.log": b"root-harbor",
            "job-1/sibling/other.txt": b"other",
            "job-1/trial-1/image-build-1.log": b"building...",
            "job-1/trial-1/image-build-blocked.log": b"blocked",
            "job-1/trial-1/sub/out.txt": b"data",
            f"job-1/trial-1/{RAW_SECRET}.txt": b"hidden-global",
            f"job-1/trial-1/{TENANT_SECRET}.txt": b"hidden-tenant",
        },
        dirs=("job-1/trial-1/sub",),
        scrubber=scrubber,
        select=lambda entry: not entry.path.endswith("blocked.log"),
    )
    rows, cuts = ta._manifest_run_rows(resolved)
    names = [r.path for r in rows]
    assert "harbor.log" in names
    assert "trial-1/image-build-1.log" in names
    assert "trial-1/sub/out.txt" in names
    assert all("sibling" not in n and RAW_SECRET not in n for n in names)
    assert cuts == []

    # Scoped directory listing applies per-run scrubber and splits files vs dirs.
    page_fn = ta.run_file_pages(resolved)
    top = page_fn("trial-1")
    assert [f.path for f in top.files] == [
        "trial-1/image-build-1.log",
        "trial-1/image-build-blocked.log",
    ]
    assert all(TENANT_SECRET not in f.path for f in top.files)
    assert top.directories == ["trial-1/sub"]

    # Cuts in an unrelated directory must not mark `trial-1/sub` truncated.
    scoped_other = ta._stored_listing(rows, ["trial-1/other/deep"], "trial-1/sub")
    assert scoped_other.truncated is False
    scoped_hit = ta._stored_listing(rows, ["trial-1/sub/deep"], "trial-1/sub")
    assert scoped_hit.truncated is True

    # `directory=None` truncates past MAX_RUN_FILES.
    monkeypatch.setattr(ta, "MAX_RUN_FILES", 1)
    capped = ta._stored_listing(rows, [], None)
    assert len(capped.files) == 1 and capped.truncated is True

    # `build_logs` returns only downloadable IMAGE_BUILD_LOG files tagged with phase.
    logs = ta.build_logs(resolved, phase="agent")
    assert [(log.phase, log.path) for log in logs] == [
        ("agent", "trial-1/image-build-1.log")
    ]


def test_read_run_file_and_open_run_file_download_text_binary_and_refusals(
    tmp_path: Path,
) -> None:
    """`read_run_file` rejects binaries; `open_run_file_download` scrubs text/binary."""
    scrubber = Scrubber([TENANT_SECRET])
    job_dir = tmp_path / "job-1"
    trial_dir = job_dir / "trial-1"
    _write_private(trial_dir / "note.txt", f"hello {TENANT_SECRET}".encode())
    _write_private(trial_dir / "pic.png", b"\x89PNG\r\n\x1a\n" + TENANT_SECRET.encode())
    _write_private(trial_dir / "arch.tar.gz", b"\x1f\x8b" + b"x" * 16)

    resolved = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=trial_dir,
        job_dir=job_dir,
        agent_name="agent",
        scrubber=scrubber,
    )
    txt = ta.read_run_file(resolved, "trial-1/note.txt")
    assert txt is not None and TENANT_SECRET not in txt.text
    assert ta.read_run_file(resolved, "trial-1/pic.png") is None

    dl_bin = ta.open_run_file_download(resolved, "trial-1/pic.png")
    assert dl_bin is not None
    bin_bytes = b"".join(cast(list[bytes], list(dl_bin.chunks)))
    assert bin_bytes.startswith(b"\x89PNG") and TENANT_SECRET.encode() not in bin_bytes

    # Nested compressed archive is neither previewable nor downloadable.
    assert ta.open_run_file_download(resolved, "trial-1/arch.tar.gz") is None
    assert ta.open_run_file_download(resolved, "trial-1/missing.txt") is None


def test_open_run_folder_archive_streams_scrubbed_tar_with_omissions_and_guards(
    tmp_path: Path,
) -> None:
    """`open_run_folder_archive` scrubs files, adds `OMITTED.txt`, stops on a change."""
    scrubber = Scrubber([TENANT_SECRET])
    job_dir = tmp_path / "job-1"
    trial_dir = job_dir / "trial-1"
    _write_private(trial_dir / "good.txt", f"token={TENANT_SECRET}\n".encode())
    _write_private(trial_dir / f"{TENANT_SECRET}.txt", b"masked-filename")
    _write_private(trial_dir / "nested.tar.gz", b"\x1f\x8b" + b"0" * 16)

    resolved = ta.ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=trial_dir,
        job_dir=job_dir,
        agent_name="agent",
        scrubber=scrubber,
    )
    download = ta.open_run_folder_archive(resolved)
    raw_gz = b"".join(cast(list[bytes], list(download.chunks)))
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(raw_gz)), mode="r:") as arch:
        names = arch.getnames()
        assert "job-1/trial-1/good.txt" in names
        assert "job-1/OMITTED.txt" in names
        good_file = arch.extractfile("job-1/trial-1/good.txt")
        omitted_file = arch.extractfile("job-1/OMITTED.txt")
        assert good_file is not None and omitted_file is not None
        good_text = good_file.read().decode("utf-8")
        omitted_text = omitted_file.read().decode("utf-8")
    assert TENANT_SECRET not in good_text and "token=" in good_text
    assert TENANT_SECRET not in omitted_text
    assert "nested.tar.gz" in omitted_text and "Not packed" in omitted_text

    # `_omission_note` includes truncation banner when `truncated=True`.
    note = ta._omission_note(["a.gz"], truncated=True)
    assert f"Only the first {ta.MAX_RUN_FILES} files" in note and "a.gz" in note

    # A file that shrinks, grows or goes between its sizing and its read raises.
    def packing() -> Iterator[bytes]:
        """An archive whose first header, sized from the file, has just left."""
        _write_private(trial_dir / "good.txt", b"as it was sized")
        chunks = cast(Iterator[bytes], ta.open_run_folder_archive(resolved).chunks)
        next(chunks)
        return chunks

    for change in (
        lambda path: _write_private(path, b"short"),
        lambda path: _write_private(path, b"much longer than sized"),
        lambda path: path.unlink(),
    ):
        chunks = packing()
        change(trial_dir / "good.txt")
        with pytest.raises(OSError, match="changed while it was packed"):
            list(chunks)

    # `_encoded` closes an abandoned generator so file descriptors are released.
    closed: list[bool] = []

    def _gen() -> Any:
        """Yield two chunks and record when the caller closes the generator."""
        try:
            yield "one"
            yield "two"
        finally:
            closed.append(True)

    enc = cast(Generator[bytes, None, None], ta._encoded(_gen()))
    assert next(enc) == b"one"
    enc.close()
    assert closed == [True]


def test_a_run_folder_archive_reads_nothing_before_it_is_sent() -> None:
    """Making the archive reads no file, and a binary is packed with no sizing read."""
    body = b"\x89PNG" + TENANT_SECRET.encode() + b"\x00"
    resolved, store = _stored_resolved(
        "job-1/trial-1",
        {"job-1/trial-1/pic.png": body},
        scrubber=Scrubber([TENANT_SECRET]),
    )

    download = ta.open_run_folder_archive(resolved)

    assert store.opened == []
    with tarfile.open(fileobj=io.BytesIO(_body(download)), mode="r:gz") as archive:
        packed = archive.extractfile("job-1/trial-1/pic.png")
        assert packed is not None
        assert packed.read() == b"\x89PNG" + b"*" * len(TENANT_SECRET) + b"\x00"
    assert store.opened == [(digest_bytes(body), len(body)), (digest_bytes(body), None)]


def test_stored_member_playback_keeps_only_visible_team_paths():
    """A retained phase tree can include other trials and masked names."""
    from dataclasses import replace

    path = "agent/lead/trajectory.json"
    resolved, _ = _stored_resolved(
        "job/trial",
        {
            "job/trial/" + path: b'{"steps":[{"message":"lead"}]}',
            "job/trial/agent/private/trajectory.json": b'{"steps":[]}',
            "job/other/agent/peer/trajectory.json": b'{"steps":[]}',
        },
        scrubber=lambda s: s.replace("private", "masked"),
    )
    assert ta.trajectory_paths(resolved) == []
    team = replace(resolved, agent_name="team-harness")
    assert ta.trajectory_paths(team) == [path]
    source = ta.read_trajectory_metrics_source(team, member_path=path)
    assert source is not None and source.document == {"steps": [{"message": "lead"}]}
    assert (
        ta.read_trajectory_metrics_source(
            team, member_path="agent/private/trajectory.json"
        )
        is None
    )


def test_member_lookup_reads_one_key_without_discovering_other_files():
    """Member playback and download use the requested key even on a large phase tree."""
    from dataclasses import replace

    class DirectOnly(dict):
        """A manifest that can serve files but cannot enumerate its whole catalog."""

        def __iter__(self):
            """Fail on a full manifest scan."""
            raise AssertionError("enumerated unrelated paths")

    name = "agent/lead/trajectory.json"
    resolved, _ = _stored_resolved("job/t", {"job/t/" + name: b'{"steps":[]}'})
    assert resolved.tree
    tree = replace(resolved.tree, entries=DirectOnly(resolved.tree.entries))
    team = replace(resolved, agent_name="team-harness", tree=tree)
    source = ta.read_trajectory_metrics_source(team, member_path=name)
    assert source is not None and source.document == {"steps": []}
    assert ta._servable_entry(team, name).name == name
    assert (
        ta.read_trajectory_metrics_source(
            team, member_path="agent/lost/trajectory.json"
        )
        is None
    )


def test_member_discovery_streams_without_sorting_or_buffering_other_seats():
    """Consume the first visible member without visiting the next member."""
    from dataclasses import replace

    first = "job/trial/agent/lead/trajectory.json"

    class StreamingManifest(dict):
        """The next file cannot be read until a consumer has taken the first."""

        def __iter__(self):
            """Detect collection of the whole manifest before serving a row."""
            yield first
            raise AssertionError("read ahead of the first member")

    resolved, _ = _stored_resolved("job/trial", {first: b"{}"})
    tree = replace(resolved.tree, entries=StreamingManifest(resolved.tree.entries))
    team = replace(resolved, agent_name="team-harness", tree=tree)
    assert next(iter(ta._team_entries(team))).name == "agent/lead/trajectory.json"


def test_team_listing_walks_the_retained_tree_once():
    """A single manifest walk preserves both steps and member traces."""
    from dataclasses import replace

    class Once(dict):
        """Detect a second traversal of the same retained manifest."""

        visits = 0

        def __iter__(self):
            """Count whole-tree walks, excluding named lookups."""
            self.visits += 1
            return super().__iter__()

    paths = {"steps/001/agent/trajectory.json", "agent/lead/trajectory.json"}
    trial, _ = _stored_resolved("job/trial", {"job/trial/" + p: b"{}" for p in paths})
    for read in (ta.list_artifacts, ta.trajectory_paths):
        entries = Once(trial.tree.entries)
        team = replace(
            trial, agent_name="team-harness", tree=replace(trial.tree, entries=entries)
        )
        rows = read(team)
        assert {r if isinstance(r, str) else r.name for r in rows} == paths
        assert entries.visits == 1


def test_list_all_sequential_trajectories():
    """A long workflow keeps its first and last steps visible and readable."""
    from dataclasses import replace

    paths = {f"steps/s{index}/agent/trajectory.json" for index in range(1001)}
    files = {"job/trial/" + p: b"{}" for p in paths}
    files["job/trial/agent/trajectory.json"] = b"{}"
    paths.add("agent/root-trajectory.json")
    trial, _ = _stored_resolved("job/trial", files)
    for agent in ("team-harness", "codex"):
        resolved = replace(trial, agent_name=agent)
        assert set(ta.trajectory_paths(resolved)) == paths
        assert ta._servable_entry(resolved, "steps/s1000/agent/trajectory.json")
        assert ta._servable_entry(resolved, "agent/root-trajectory.json")


def test_single_step_and_report_reads_skip_trajectory_inventory(monkeypatch):
    """A report listing or point lookup does not build all step trajectories."""
    trace = "steps/last/agent/trajectory.json"
    report = "steps/last/verifier/reward-details.json"
    root = "verifier/reward-details.json"
    paths = [trace, report, root, "steps/hidden/verifier/reward-details.json"]
    trial, _ = _stored_resolved(
        "j/t",
        {"j/t/" + path: b"{}" for path in paths},
        scrubber=lambda path: path.replace("hidden", "masked"),
    )

    def unexpected(*args, **kwargs):
        """Refuse to build an inventory when the exact file is known."""
        raise AssertionError("built a trajectory inventory")

    monkeypatch.setattr(ta, "_agent_trajectory_entries", unexpected)
    assert ta.list_grading_reports(trial) == {report: 2, root: 2}
    for path in (trace, report, root):
        assert ta._servable_entry(trial, path).name == path
    assert ta._servable_entry(trial, "steps/../agent/trajectory.json") is None
    assert (
        ta._servable_entry(trial, "steps/hidden/verifier/reward-details.json") is None
    )
    source = ta.read_trajectory_metrics_source(trial, step_names=["last"])
    assert source is not None


def test_artifact_cursor_limits_step_work_without_hiding_long_trials(monkeypatch):
    """A caller gets all groups exactly once, even if the next manifest reverses."""
    from dataclasses import replace

    files = {f"j/t/steps/s{i}/agent/trajectory.json": b"{}" for i in range(1001)}
    files.update(
        {
            "j/t/agent/lead/trajectory.json": b"{}",
            "j/t/agent/trajectory.json": b"{}",
            "j/t/verifier/reward-details.json": b"{}",
        }
    )
    original = ta._stat_entry
    visited = set()

    def counted(entry):
        """Observe only groups opened by this page, including missing files."""
        if entry.name.startswith("steps/"):
            visited.add(entry.name.split("/")[1])
        return original(entry)

    monkeypatch.setattr(ta, "_stat_entry", counted)
    trial, _ = _stored_resolved("j/t", files)
    first, cursor = ta.artifact_page(replace(trial, agent_name="team-harness"), "")
    assert cursor and len(visited) <= 1000
    visited.clear()
    trial, _ = _stored_resolved("j/t", dict(reversed(files.items())))
    second, end = ta.artifact_page(replace(trial, agent_name="team-harness"), cursor)
    assert end is None and len(visited) <= 2
    names = [row.name for row in first + second]
    assert len(names) == len(files)
    assert set(names) == {path.removeprefix("j/t/") for path in files} - {
        "agent/trajectory.json"
    } | {"agent/root-trajectory.json"}


_STEP_SEATS = [
    "steps/one/agent/dev/trajectory.json",
    "steps/one/agent/lead/trajectory.json",
    "steps/two/agent/lead/trajectory.json",
]


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "local"])
def test_a_team_lists_and_opens_each_steps_seat_traces(tmp_path, stored):
    """Harbor moves the seats' folders into the step, on every lane."""
    from dataclasses import replace

    files = {
        path: json.dumps({"steps": [{"step_id": 1, "message": path}]}).encode()
        for path in reversed(_STEP_SEATS)
    }
    files["steps/one/verifier/reward-details.json"] = b"{}"
    if stored:
        trial, _ = _stored_resolved("j/t", {"j/t/" + p: b for p, b in files.items()})
    else:
        for path, body in files.items():
            (tmp_path / "t" / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / "t" / path).write_bytes(body)
        trial = ta.ResolvedTrialArtifacts(uuid4(), tmp_path / "t", tmp_path, "codex")
    assert not set(ta.trajectory_paths(trial)) & set(_STEP_SEATS)
    assert ta._servable_entry(trial, _STEP_SEATS[0]) is None

    team = replace(trial, agent_name="team-harness")
    assert sorted(ta.trajectory_paths(team)) == _STEP_SEATS
    rows, more = ta.artifact_page(team, "")
    assert more is None
    # Seats come in step order, as an ordinary trial's steps do.
    assert [row.name for row in rows] == [
        *_STEP_SEATS,
        "steps/one/verifier/reward-details.json",
    ]
    for path in _STEP_SEATS:
        assert ta._servable_entry(team, path).name == path
        source = ta.read_trajectory_metrics_source(team, member_path=path)
        # As the seat wrote it: a combined document would relabel its steps.
        assert source is not None and source.document == json.loads(files[path])
    absent = "steps/two/agent/dev/trajectory.json"
    assert ta.read_trajectory_metrics_source(team, member_path=absent) is None


def test_a_step_seat_listing_walks_the_retained_tree_once():
    """The walk that finds the steps finds their seats too, and hides masked names."""
    from dataclasses import replace

    class Once(dict):
        """Count whole-tree walks of one retained manifest."""

        visits = 0

        def __iter__(self):
            """Count this walk."""
            self.visits += 1
            return super().__iter__()

    files = {f"j/t/{path}": b"{}" for path in _STEP_SEATS}
    files["j/t/steps/two/agent/private/trajectory.json"] = b"{}"
    trial, _ = _stored_resolved(
        "j/t", files, scrubber=lambda s: s.replace("private", "masked")
    )
    entries = Once(trial.tree.entries)
    team = replace(
        trial, agent_name="team-harness", tree=replace(trial.tree, entries=entries)
    )
    assert sorted(ta.trajectory_paths(team)) == _STEP_SEATS
    assert entries.visits == 1


@pytest.mark.parametrize("cursor", ["", "0"], ids=["first-page", "later-page"])
async def test_the_list_asked_without_outputs_never_opens_an_archive(
    monkeypatch, cursor
):
    """STA-1602: an archive is read whole to name its files, and traces skip that."""
    from dataclasses import replace
    from types import SimpleNamespace

    from fastapi import Response

    from ge_api.routers import trials

    trace = "agent/lead/trajectory.json"
    manifest = [{"status": "ok", "type": "file", "destination": "artifacts/out.tar.gz"}]
    resolved, store = _stored_resolved(
        "j/t",
        {
            f"j/t/{trace}": b"{}",
            "j/t/artifacts/manifest.json": json.dumps(manifest).encode(),
            "j/t/artifacts/out.tar.gz": _build_tar(
                [("notes.txt", b"n", "file")], gzipped=True
            ),
        },
    )

    async def found(*_args, **_kwargs):
        """The resolve and its permission check have their own tests."""
        return replace(resolved, agent_name="team-harness")

    monkeypatch.setattr(trials, "_resolve_trial_artifacts", found)

    async def listed(**asked):
        """The route's answer for one query string."""
        return await trials.list_trial_artifacts(
            principal=None,
            session=None,
            services=SimpleNamespace(secrets=None),
            artifact_storage=None,
            original_artifact_storage=None,
            lane_outputs=None,
            trial_id=resolved.trial_id,
            response=Response(),
            cursor=cursor,
            **asked,
        )

    traces = await listed(outputs=False)
    assert [row.name for row in traces] == [trace]
    assert store.opened == []
    if not cursor:
        everything = await listed(outputs=True)
        assert [row.name for row in everything] == [trace, "artifacts/out.tar.gz"]
        assert [member.name for member in everything[1].members] == ["notes.txt"]


async def test_open_job_trial_raises_outage_on_shared_cas_and_keeps_corrupt_none(
    monkeypatch,
) -> None:
    """STA-1583: shared-CAS outages raise LaneOutputUnavailable; refusals stay None."""
    from ge_api.services.run_outputs import JobOutputReference, LaneOutputUnavailable
    from ge_core.layer_manifest import LayerManifestError
    from ge_core.storage_stream import TooLarge

    ref = JobOutputReference(None, cast(ObjectStorage, object()), "sha256:" + "a" * 64)
    assert ref.owned is False

    async def fail_outage(_ref):
        """Simulate a shared-bucket network or 503 failure."""
        raise RuntimeError("gcs 503")

    monkeypatch.setattr(ta, "load_stored_tree", fail_outage)
    with pytest.raises(LaneOutputUnavailable):
        await ta.open_job_trial(
            ref, trial_id=uuid4(), trial_name="trial-1", agent_name="codex"
        )

    owned_ref = JobOutputReference(
        None, cast(ObjectStorage, object()), "sha256:" + "a" * 64, owned=True
    )
    for refused in (
        CorruptObject("bad sha"),
        LayerManifestError("bad manifest"),
        TooLarge("manifest exceeds cap"),
    ):

        async def fail_refused(_ref, exc=refused):
            """Simulate a corrupt or oversized manifest object."""
            raise exc

        monkeypatch.setattr(ta, "load_stored_tree", fail_refused)
        assert (
            await ta.open_job_trial(
                ref, trial_id=uuid4(), trial_name="trial-1", agent_name="codex"
            )
            is None
        )
        with pytest.raises(LaneOutputUnavailable):
            await ta.open_job_trial(
                owned_ref, trial_id=uuid4(), trial_name="trial-1", agent_name="codex"
            )


async def test_locate_job_trial_falls_back_when_retained_original_raises_outage(
    monkeypatch,
) -> None:
    """A shared-CAS outage on a retained CLI original still falls back to projection."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services.run_outputs import LaneOutputUnavailable

    digest = "sha256:" + "b" * 64
    storage = SimpleNamespace(exists=AsyncMock(return_value=True))
    fallback = ta.ResolvedTrialArtifacts(
        uuid4(), PurePosixPath("t"), PurePosixPath("."), "codex"
    )
    session = SimpleNamespace(close=AsyncMock())
    trial = SimpleNamespace(
        trial_id=fallback.trial_id, trial_name="t", agent_name="codex"
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        purged_at=None,
        output_dir=f"cas:{digest}",
        harbor_job_config={
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": digest,
            }
        },
    )
    monkeypatch.setattr(
        ta, "open_job_trial", AsyncMock(side_effect=LaneOutputUnavailable("cas down"))
    )
    monkeypatch.setattr(ta, "resolve_job_trial", AsyncMock(return_value=fallback))

    result = await ta._locate_job_trial(
        session,  # type: ignore[arg-type]
        trial,  # type: ignore[arg-type]
        job,  # type: ignore[arg-type]
        storage=cast(ObjectStorage, storage),
        original_storage=cast(ObjectStorage, storage),
        lane_output_storage=None,
        phase=None,
    )
    assert result is fallback
