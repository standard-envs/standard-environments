from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from gcs_test_support import (
    FakeBucket,
    FakeStorageClient,
    gcs_storage,
    google_exception,
    key_for,
)

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import (
    UNSHIPPED_PATHS,
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    layered_source,
    put_run_tree,
)
from ge_core.ports.storage import MAX_MATERIALISATION_LOGICAL_SIZE_BYTES, ObjectStorage


@pytest.fixture(params=["local", "gcs"])
def storage_case(request) -> str:
    return request.param


def _storage(case: str, tmp_path: Path) -> tuple[ObjectStorage, FakeBucket | None]:
    if case == "local":
        return LocalFileStorage(tmp_path / "local-cas"), None
    client = FakeStorageClient()
    bucket = client.bucket("ticket-119-contract")
    storage = gcs_storage(client, bucket.name)
    bucket.precondition_error = google_exception(
        "PreconditionFailed", "conditional create replay"
    )
    return storage, bucket


def _archive_tree(root: Path) -> Path:
    (root / "empty").mkdir(parents=True)
    (root / "nested").mkdir()
    (root / "nested" / "payload.txt").write_bytes(b"archive payload\n")
    (root / "run.sh").write_bytes(b"#!/bin/sh\nexit 0\n")
    (root / "run.sh").chmod(0o755)
    os.link(root / "nested" / "payload.txt", root / "duplicate.txt")
    return root


def _layered_tree(root: Path) -> Path:
    (root / "empty-dir").mkdir(parents=True)
    (root / "bin").mkdir()
    (root / "empty-file").write_bytes(b"")
    (root / "plain.txt").write_bytes(b"duplicate bytes\n")
    (root / "bin" / "executable").write_bytes(b"duplicate bytes\n")
    (root / "bin" / "executable").chmod(0o755)
    os.link(root / "plain.txt", root / "hardlink-copy.txt")
    (root / "unique.txt").write_bytes(b"unique bytes\n")
    return root


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


async def test_put_file_streams_expected_digest_and_replays(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    source = tmp_path / "evidence.bin"
    source.write_bytes(b"ticket-116-streamed-evidence\n")
    expected = digest_bytes(source.read_bytes())

    first = await storage.put_file(
        source,
        expected_digest=expected,
        content_type="application/octet-stream",
    )
    replay = await storage.put_file(
        source,
        expected_digest=expected,
        content_type="application/octet-stream",
    )

    assert first.digest == expected
    assert first.size_bytes == source.stat().st_size
    assert replay == first
    assert await storage.get_bytes(expected) == source.read_bytes()


async def test_put_file_refuses_wrong_expected_digest(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    source = tmp_path / "evidence.bin"
    source.write_bytes(b"ticket-116-streamed-evidence\n")

    with pytest.raises(ValueError, match="expected digest"):
        await storage.put_file(source, expected_digest="sha256:" + "0" * 64)

    assert [digest async for digest in storage.iter_digests()] == []


async def test_bytes_and_archive_roundtrip_is_deterministic(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    payload = b"empty-safe bytes\x00"
    first_bytes = await storage.put_bytes(payload)
    second_bytes = await storage.put_bytes(payload)
    assert first_bytes.digest == second_bytes.digest
    assert await storage.get_bytes(first_bytes.digest) == payload

    first_tree = _archive_tree(tmp_path / "archive-one")
    second_tree = _archive_tree(tmp_path / "archive-two")
    first = await storage.put_dir(first_tree)
    second = await storage.put_dir(second_tree)
    assert first.digest == second.digest

    restored = tmp_path / "archive-restored"
    await storage.extract_dir(first.digest, restored)
    assert _files(restored) == _files(first_tree)
    assert (restored / "empty").is_dir()
    assert LocalFileStorage.archive_dir(restored) == LocalFileStorage.archive_dir(
        first_tree
    )


async def test_layered_roundtrip_preserves_empty_dirs_modes_duplicates_and_size(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    source = _layered_tree(tmp_path / "layered")
    expected_new_bytes = len(b"duplicate bytes\n") + len(b"unique bytes\n")
    expected_archive = LocalFileStorage.archive_dir(source)

    first = await storage.put_dir_layered(source)
    replay = await storage.put_dir_layered(source)
    target = tmp_path / "materialised"
    await storage.materialise_dir(first.digest, target)

    assert first.size_bytes == expected_new_bytes
    assert replay.size_bytes == 0
    assert replay.digest == first.digest
    assert _files(target) == _files(source)
    assert (target / "empty-dir").is_dir()
    assert (target / "empty-file").is_file()
    assert (target / "empty-file").stat().st_size == 0
    assert (
        target.joinpath("plain.txt").stat().st_ino
        != target.joinpath("hardlink-copy.txt").stat().st_ino
    )
    assert target.joinpath("plain.txt").stat().st_mode & 0o777 == 0o644
    assert target.joinpath("bin/executable").stat().st_mode & 0o777 == 0o755
    assert LocalFileStorage.archive_dir(target) == expected_archive


def _linked_run_tree(root: Path) -> Path:
    """Links in a trial's artifacts, shaped like the 2026-10-28 failed ships."""
    app = root / "artifacts" / "app"
    (app / "node_modules" / "mocha" / "bin").mkdir(parents=True)
    (app / "node_modules" / "mocha" / "bin" / "_mocha").write_bytes(b"#!/bin/sh\n")
    (app / "node_modules" / "mocha" / "bin" / "_mocha").chmod(0o755)
    (app / "node_modules" / ".bin").mkdir()
    # npm install's bin links; a dangling one when the package went away.
    (app / "node_modules" / ".bin" / "_mocha").symlink_to("../mocha/bin/_mocha")
    (app / "node_modules" / ".bin" / "gone").symlink_to("../gone/bin/gone")
    # 0d6d24b8: a venv's interpreter; 2aa783dd: codex's arg0 shim.
    (app / ".venv" / "bin").mkdir(parents=True)
    (app / ".venv" / "bin" / "python").symlink_to("/usr/local/bin/python3")
    shim = root / "artifacts" / "root" / ".codex" / "tmp" / "arg0-linux" / "codex-x"
    shim.mkdir(parents=True)
    (shim / "apply_patch").symlink_to("/usr/local/bin/codex")
    # 184d873d: a link inside the workspace's test certificates.
    certs = root / "artifacts" / "workspace" / "certs"
    (certs / "ca").mkdir(parents=True)
    (certs / "ca" / "root.pem").write_bytes(b"pem\n")
    (certs / "client-ca").symlink_to("ca")
    (app / "up").symlink_to("../../..")
    os.mkfifo(app / "pipe")
    return root


async def test_a_layered_put_resolving_links_ships_the_in_tree_file_links_only(
    storage_case: str, tmp_path: Path
) -> None:
    """An in-tree link to a file ships as a link to that file's bytes; every other link
    and the fifo are left out, and the rest ships."""
    storage, _bucket = _storage(storage_case, tmp_path)
    source = _linked_run_tree(tmp_path / "run")
    with pytest.raises(ValueError, match="regular paths"):
        await storage.put_dir_layered(source)

    stored = await storage.put_dir_layered(source, resolve_links=True)
    target = tmp_path / "materialised"
    await storage.materialise_dir(stored.digest, target)

    shipped = target / "artifacts" / "app" / "node_modules" / ".bin" / "_mocha"
    assert shipped.is_symlink()
    assert shipped.read_bytes() == b"#!/bin/sh\n"
    assert shipped.stat().st_mode & 0o777 == 0o755
    assert (target / "artifacts" / "workspace" / "certs" / "ca" / "root.pem").is_file()
    assert layered_source(source, resolve_links=True).left_out == [
        "artifacts/app/.venv/bin/python",
        "artifacts/app/node_modules/.bin/gone",
        "artifacts/app/pipe",
        "artifacts/app/up",
        "artifacts/root/.codex/tmp/arg0-linux/codex-x/apply_patch",
        "artifacts/workspace/certs/client-ca",
    ]
    for left_out in layered_source(source, resolve_links=True).left_out:
        assert not (target / left_out).exists()
        assert not (target / left_out).is_symlink()


async def test_a_run_tree_link_ships_only_when_it_lands_inside_its_own_trial(
    storage_case: str, tmp_path: Path
) -> None:
    """Review 2026-10-28: a run folder's own files (harbor.log, job.yaml, the evidence
    key) and other trials are outside a trial's links, so none ships at an artifact."""
    storage, _bucket = _storage(storage_case, tmp_path)
    run = tmp_path / "run"
    trial = run / "jobs" / "job-1" / "trial-1"
    app = trial / "artifacts" / "app"
    (app / "node_modules" / "pkg").mkdir(parents=True)
    (app / "node_modules" / "pkg" / "cli.js").write_bytes(b"cli\n")
    (app / "node_modules" / ".bin").mkdir()
    (app / "node_modules" / ".bin" / "cli").symlink_to("../pkg/cli.js")
    (run / "harbor.log").write_bytes(b"run log\n")
    other = run / "jobs" / "job-1" / "trial-2" / "artifacts"
    other.mkdir(parents=True)
    (other / "out.txt").write_bytes(b"another trial\n")
    (app / "log").symlink_to("../../../../../harbor.log")
    (app / "neighbour").symlink_to("../../../trial-2/artifacts/out.txt")

    stored = await put_run_tree(storage, run)
    target = tmp_path / "materialised"
    await storage.materialise_dir(stored.digest, target)

    shipped = target / "jobs" / "job-1" / "trial-1" / "artifacts" / "app"
    assert (shipped / "node_modules" / ".bin" / "cli").read_bytes() == b"cli\n"
    assert not (shipped / "log").exists()
    assert not (shipped / "neighbour").exists()
    assert json.loads((target / UNSHIPPED_PATHS).read_text()) == [
        "jobs/job-1/trial-1/artifacts/app/log",
        "jobs/job-1/trial-1/artifacts/app/neighbour",
    ]


async def test_run_tree_round_trips_a_file_link(
    storage_case: str, tmp_path: Path
) -> None:
    """preact-3567: `node_modules/.bin/karma` is a link, and a regrade's `git add`
    saw a file where the repo tracks a link."""
    storage, _bucket = _storage(storage_case, tmp_path)
    run = tmp_path / "run"
    modules = (
        run / "jobs" / "job-1" / "trial-1" / "artifacts" / "testbed" / "node_modules"
    )
    (modules / "karma" / "bin").mkdir(parents=True)
    (modules / "karma" / "bin" / "karma").write_bytes(b"#!/usr/bin/env node\n")
    (modules / "karma" / "bin" / "karma").chmod(0o755)
    (modules / ".bin").mkdir()
    (modules / ".bin" / "karma").symlink_to("../karma/bin/karma")

    stored = await put_run_tree(storage, run)
    target = tmp_path / "materialised"
    await storage.materialise_dir(stored.digest, target)

    shipped = (
        target / "jobs" / "job-1" / "trial-1" / "artifacts" / "testbed" / "node_modules"
    )
    assert os.path.islink(shipped / ".bin" / "karma")
    assert os.readlink(shipped / ".bin" / "karma") == "../karma/bin/karma"
    assert (shipped / ".bin" / "karma").read_bytes() == b"#!/usr/bin/env node\n"
    assert not os.path.islink(shipped / "karma" / "bin" / "karma")


async def test_a_run_tree_names_what_it_left_out_and_a_link_free_one_is_unchanged(
    storage_case: str, tmp_path: Path
) -> None:
    """Every lane ships its run folder through `put_run_tree`: the folder itself
    records the left-out paths, and a folder with none keeps a plain put's digest."""
    storage, _bucket = _storage(storage_case, tmp_path)
    linked = _linked_run_tree(tmp_path / "linked")
    plain = _layered_tree(tmp_path / "plain")
    plain_digest = (await storage.put_dir_layered(plain)).digest

    stored = await put_run_tree(storage, linked)
    target = tmp_path / "materialised"
    await storage.materialise_dir(stored.digest, target)

    assert json.loads((target / UNSHIPPED_PATHS).read_text()) == (
        layered_source(linked, resolve_links=True).left_out
    )
    assert (await put_run_tree(storage, plain)).digest == plain_digest
    assert not (plain / UNSHIPPED_PATHS).exists()


async def test_materialise_missing_and_corrupt_manifests_leaves_no_partial_target(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    absent = "sha256:" + "0" * 64
    absent_target = tmp_path / "absent-target"
    with pytest.raises(FileNotFoundError):
        await storage.materialise_dir(absent, absent_target)
    assert not absent_target.exists()

    malformed = await storage.put_bytes(b"not a layer manifest")
    malformed_target = tmp_path / "malformed-target"
    with pytest.raises(ValueError, match="manifest|json|utf-8|canonical"):
        await storage.materialise_dir(malformed.digest, malformed_target)
    assert not malformed_target.exists()


async def test_materialise_rejects_shared_logical_size_limit_without_large_data(
    storage_case: str, tmp_path: Path
) -> None:
    storage, bucket = _storage(storage_case, tmp_path)
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="within-limit",
                digest="sha256:" + "1" * 64,
                size=MAX_MATERIALISATION_LOGICAL_SIZE_BYTES,
            ),
            LayerEntry(path="one-byte-over", digest="sha256:" + "2" * 64, size=1),
        ]
    )
    stored = await storage.put_bytes(manifest)
    if bucket is not None:
        bucket.remote_calls.clear()
    target = tmp_path / "oversized-target"

    with pytest.raises(ValueError, match="256|logical|size"):
        await storage.materialise_dir(stored.digest, target)

    assert not target.exists()
    if bucket is not None:
        assert [operation for operation, _kwargs in bucket.remote_calls] == [
            "reload",
            "download_as_bytes",
        ]


async def test_materialise_missing_layer_blob_removes_every_partial_file(
    storage_case: str, tmp_path: Path
) -> None:
    storage, bucket = _storage(storage_case, tmp_path)
    source = tmp_path / "missing-blob-source"
    source.mkdir()
    (source / "a-present.txt").write_bytes(b"written before missing blob")
    (source / "z-missing.txt").write_bytes(b"delete this blob")
    manifest = await storage.put_dir_layered(source)
    entries = decode_layer_manifest(await storage.get_bytes(manifest.digest))
    missing = next(entry.digest for entry in entries if entry.path == "z-missing.txt")
    assert missing is not None
    if bucket is None:
        assert isinstance(storage, LocalFileStorage)
        storage._path_for(missing).unlink()
    else:
        bucket.delete_digest(missing)

    target = tmp_path / "missing-blob-target"
    with pytest.raises(FileNotFoundError):
        await storage.materialise_dir(manifest.digest, target)

    assert not target.exists() or list(target.rglob("*")) == []


async def test_materialise_corrupt_blob_is_refused_and_partial_target_is_removed(
    storage_case: str, tmp_path: Path
) -> None:
    storage, bucket = _storage(storage_case, tmp_path)
    source = _layered_tree(tmp_path / "corrupt-blob-source")
    manifest = await storage.put_dir_layered(source)
    entries = decode_layer_manifest(await storage.get_bytes(manifest.digest))
    corrupt_digest = next(
        entry.digest for entry in entries if entry.path == "unique.txt"
    )
    assert corrupt_digest is not None
    if bucket is None:
        assert isinstance(storage, LocalFileStorage)
        storage._path_for(corrupt_digest).write_bytes(b"corrupt")
    else:
        bucket.objects[key_for(corrupt_digest)].data = b"corrupt"

    target = tmp_path / "corrupt-blob-target"
    with pytest.raises(ValueError, match="digest|sha256|integrity|blob|content"):
        await storage.materialise_dir(manifest.digest, target)

    assert not target.exists() or list(target.rglob("*")) == []


async def test_materialise_refuses_unsafe_manifest_and_targets(
    storage_case: str, tmp_path: Path
) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    blob = await storage.put_bytes(b"escape")
    unsafe = json.dumps(
        {
            "entries": [
                {
                    "digest": blob.digest,
                    "mode": "0644",
                    "path": "../escape",
                    "size": 6,
                }
            ],
            "version": 3,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    manifest = await storage.put_bytes(unsafe)
    unsafe_target = tmp_path / "unsafe-target"
    with pytest.raises(ValueError, match="path|unsafe|canonical"):
        await storage.materialise_dir(manifest.digest, unsafe_target)
    assert not (tmp_path / "escape").exists()
    assert not unsafe_target.exists()

    valid = await storage.put_dir_layered(_layered_tree(tmp_path / "valid-source"))
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    marker = nonempty / "keep"
    marker.write_bytes(b"do not replace")
    with pytest.raises(ValueError, match="empty|target|directory"):
        await storage.materialise_dir(valid.digest, nonempty)
    assert marker.read_bytes() == b"do not replace"

    real_directory = tmp_path / "real-directory"
    real_directory.mkdir()
    symlink_target = tmp_path / "symlink-target"
    symlink_target.symlink_to(real_directory, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink|target|directory"):
        await storage.materialise_dir(valid.digest, symlink_target)
    assert list(real_directory.iterdir()) == []


async def test_stat_and_delete_roundtrip(storage_case: str, tmp_path: Path) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    stored = await storage.put_bytes(b"459 delete-by-digest payload")

    assert await storage.stat(stored.digest) == stored.size_bytes
    assert await storage.delete(stored.digest) is True

    assert not await storage.exists(stored.digest)
    with pytest.raises(FileNotFoundError):
        await storage.stat(stored.digest)
    # Idempotent: deleting an already-gone digest reports false, not an error.
    assert await storage.delete(stored.digest) is False


async def test_stat_missing_digest_raises(storage_case: str, tmp_path: Path) -> None:
    storage, _bucket = _storage(storage_case, tmp_path)
    with pytest.raises(FileNotFoundError):
        await storage.stat("sha256:" + "0" * 64)


async def test_materialise_select_fetches_only_the_chosen_entries(
    storage_case: str, tmp_path: Path
) -> None:
    """445: a reader that needs one trial must not pull a 1.4 GB sibling archive;
    an unselected entry's blob is never read, so it may even be missing."""
    storage, bucket = _storage(storage_case, tmp_path)
    source = tmp_path / "tree"
    (source / "jobs" / "j" / "trial-a" / "agent").mkdir(parents=True)
    (source / "jobs" / "j" / "trial-a" / "agent" / "trajectory.json").write_text("{}")
    (source / "jobs" / "j" / "trial-a" / "artifacts").mkdir()
    (source / "jobs" / "j" / "trial-a" / "artifacts" / "huge.tar.gz").write_bytes(
        b"pretend this is 1.4 GB"
    )
    (source / "harbor.log").write_text("log\n")
    stored = await storage.put_dir_layered(source)
    entries = decode_layer_manifest(await storage.get_bytes(stored.digest))
    huge = next(e for e in entries if e.path.endswith("huge.tar.gz"))
    assert huge.digest is not None
    if bucket is not None:
        bucket.delete_digest(huge.digest)
    else:
        storage._path_for(huge.digest).unlink()  # type: ignore[attr-defined]

    target = tmp_path / "slice"
    await storage.materialise_dir(
        stored.digest, target, select=lambda entry: not entry.path.endswith(".tar.gz")
    )

    assert (target / "harbor.log").read_text() == "log\n"
    assert (target / "jobs/j/trial-a/agent/trajectory.json").read_text() == "{}"
    assert not (target / "jobs/j/trial-a/artifacts/huge.tar.gz").exists()
