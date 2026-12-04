"""Pointer decisions: empty digests, a zero-byte file, and manifest expansion."""

from __future__ import annotations

import pytest

from ge_api.services.repo_import_pointers import (
    allowed_pointer_manifests,
    expand_pointers,
    parse_kept_pointers,
)
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.ports.storage import StoredObject
from ge_core.repo_tasks import POINTER_SUFFIX, StorePointer

FILE = "sha256:" + "cd" * 32


class _Bytes:
    """Prefix reads of manifests staged by digest."""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        """Bytes `get_prefix` returns for a digest."""
        self.blobs = blobs

    async def get_prefix(self, digest: str, size: int) -> bytes:
        """The staged bytes, or a missing object."""
        del size
        if digest not in self.blobs:
            raise FileNotFoundError(digest)
        return self.blobs[digest]


def _pointer(folder: str, manifest: str) -> tuple[TreeEntry, StorePointer]:
    """A parsed pointer file whose folder is *folder*."""
    entry = TreeEntry(f"{folder}{POINTER_SUFFIX}", "100644", "blob", "b" * 40, 1)
    return entry, StorePointer(manifest=manifest)


def _manifest(*names: str) -> tuple[str, bytes]:
    """A one-folder manifest and the digest it hashes to."""
    raw = encode_layer_manifest(
        [LayerEntry(path=name, digest=FILE, size=1) for name in names]
    )
    return digest_bytes(raw), raw


async def test_no_digests_allow_nothing() -> None:
    """An empty pointer set does not ask which manifests the owner may name."""

    class _Session:
        """A session that fails if the empty set still queries."""

        async def scalar(self, statement: object) -> object:
            """No role is read when nothing was asked."""
            del statement
            raise AssertionError("empty digests still read a role")

    assert await allowed_pointer_manifests(_Session(), "owner", set()) == set()


async def test_a_kept_pointer_of_no_bytes_is_not_a_pointer() -> None:
    """Size 0 is empty bytes, so a store that holds a real pointer is not read."""
    body = b'manifest = "sha256:' + b"ab" * 32 + b'"\n'
    git_sha = "ab" * 20
    digest = "sha256:" + "ef" * 32
    storage = _Bytes({digest: body})
    entry = TreeEntry(f"vendor{POINTER_SUFFIX}", "100644", "blob", git_sha, 0)
    stored = StoredObject(digest=digest, size_bytes=0)
    with pytest.raises(ValueError, match="not a content-store pointer"):
        await parse_kept_pointers(storage, [entry], {git_sha: stored})


async def test_an_unallowed_manifest_and_a_missing_one_refuse_alike() -> None:
    """Both refusals name the pointer and say the manifest is not in the store."""
    digest, raw = _manifest("readme.txt")
    missing = "sha256:" + "11" * 32
    entry, pointer = _pointer("vendor", digest)
    allowed_missing, missing_pointer = _pointer("vendor", missing)
    unallowed = await _refuse(entry, pointer, set(), _Bytes({digest: raw}))
    gone = await _refuse(allowed_missing, missing_pointer, {missing}, _Bytes({}))
    assert unallowed == f"{entry.path}: {digest} is not in the content store"
    assert gone == f"{allowed_missing.path}: {missing} is not in the content store"


async def _refuse(entry, pointer, allowed, storage) -> str:
    """The refusal text, or a blank string when expansion succeeded."""
    try:
        await expand_pointers(storage, set(), [(entry, pointer)], allowed)
    except ValueError as exc:
        return str(exc)
    return ""


async def test_a_path_the_commit_already_has_is_refused() -> None:
    """A pointer may not name a path the folder already committed."""
    digest, raw = _manifest("readme.txt")
    entry, pointer = _pointer("vendor", digest)
    with pytest.raises(ValueError, match="both committed and named"):
        await expand_pointers(
            _Bytes({digest: raw}),
            {"vendor/readme.txt"},
            [(entry, pointer)],
            {digest},
        )


async def test_one_past_the_entry_cap_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap counts committed files plus the ones a pointer names."""
    monkeypatch.setattr("ge_api.services.repo_import_pointers.MAX_BUNDLE_ENTRIES", 1)
    digest, raw = _manifest("one.txt", "two.txt")
    entry, pointer = _pointer("vendor", digest)
    with pytest.raises(ValueError, match="more than 1 entries"):
        await expand_pointers(
            _Bytes({digest: raw}), set(), [(entry, pointer)], {digest}
        )


async def test_a_pointer_inside_the_cap_names_its_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One file at a cap of one is the pointer's folder, not a refusal."""
    monkeypatch.setattr("ge_api.services.repo_import_pointers.MAX_BUNDLE_ENTRIES", 1)
    digest, raw = _manifest("one.txt")
    entry, pointer = _pointer("vendor", digest)
    found = await expand_pointers(
        _Bytes({digest: raw}), set(), [(entry, pointer)], {digest}
    )
    assert set(found) == {"vendor/one.txt"}
