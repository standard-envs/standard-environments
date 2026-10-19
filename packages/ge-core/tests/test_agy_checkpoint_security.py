"""SQLite retention binds native state to checked files despite pathname swaps."""

import base64
import io
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from test_agy_checkpoint import NATIVE_SCHEMA
from test_agy_checkpoint import native_database as native_database

from ge_core.agy_checkpoint import masked_database
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.plugin_exec import store_traces


def _rows(envelope: str) -> list[tuple[str]]:
    """Read retained trajectory identifiers without depending on SQLite page layout."""
    with sqlite3.connect(":memory:") as connection:
        connection.deserialize(base64.b64decode(json.loads(envelope)["data"]))
        return connection.execute(
            "SELECT trajectory_id FROM trajectory_meta"
        ).fetchall()


def _outside_database(path: Path) -> Path:
    """Create a second valid native database whose contents must never be retained."""
    with sqlite3.connect(path) as connection:
        connection.executescript(NATIVE_SCHEMA)
        connection.execute(
            "INSERT INTO trajectory_meta VALUES ('outside-private-state', '', 1, 0)"
        )
    return path


def test_checkpoint_does_not_reopen_swapped_database_path(
    native_database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A swap immediately before SQLite opens cannot redirect retention outside HOME."""
    outside = _outside_database(tmp_path / "outside.db")
    with sqlite3.connect(native_database) as connection:
        connection.execute(
            "INSERT INTO trajectory_meta VALUES ('allowed-state', '', 1, 0)"
        )
    connect = sqlite3.connect
    swapped = False

    def swap_before_connect(database, *args, **kwargs):
        """Replace the untrusted pathname at the SQLite open boundary."""
        nonlocal swapped
        if database != ":memory:" and not swapped:
            native_database.unlink()
            native_database.symlink_to(outside)
            swapped = True
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", swap_before_connect)
    output = io.StringIO()
    masked_database(native_database, output, lambda text: text)
    assert swapped
    assert _rows(output.getvalue()) == [("allowed-state",)]


@pytest.mark.parametrize("linked_parent", [False, True])
def test_checkpoint_rejects_symlink_database_paths(tmp_path: Path, linked_parent: bool):
    """The shared boundary rejects linked files and linked parent directories."""
    outside = _outside_database(tmp_path / "outside.db")
    if linked_parent:
        linked = tmp_path / "linked"
        linked.symlink_to(tmp_path, target_is_directory=True)
        source = linked / outside.name
    else:
        source = tmp_path / "linked.db"
        source.symlink_to(outside)
    output = io.StringIO()
    with pytest.raises((OSError, ValueError)):
        masked_database(source, output, lambda text: text)
    assert output.getvalue() == ""


def test_checkpoint_rejects_source_swap_during_hardlink(
    native_database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A hardlink created from a swapped source must fail its inode check."""
    outside = _outside_database(tmp_path / "outside.db")
    link = os.link

    def swap_before_link(source, destination, *args, **kwargs):
        """Replace the original name after its descriptor has been verified."""
        if str(source) == native_database.name:
            native_database.unlink()
            native_database.symlink_to(outside)
        return link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", swap_before_link)
    output = io.StringIO()
    with pytest.raises((OSError, ValueError)):
        masked_database(native_database, output, lambda text: text)
    assert output.getvalue() == ""


def test_checkpoint_rejects_a_different_checked_inode(
    native_database: Path, tmp_path: Path
):
    """A caller's checked descriptor identity survives the SQLite masking boundary."""
    outside = _outside_database(tmp_path / "outside.db")
    checked = native_database.stat()
    native_database.unlink()
    outside.rename(native_database)
    output = io.StringIO()
    with pytest.raises(ValueError, match="not the checked file"):
        masked_database(
            native_database,
            output,
            lambda text: text,
            identity=(checked.st_dev, checked.st_ino),
        )
    assert output.getvalue() == ""


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_checkpoint_rejects_symlink_journals(
    native_database: Path, tmp_path: Path, suffix: str
):
    """SQLite sidecar files receive the same nofollow checks as the main database."""
    outside = tmp_path / "outside-journal"
    outside.write_bytes(b"outside-private-state")
    for name in ("-wal", "-shm"):
        Path(str(native_database) + name).touch()
    journal = Path(str(native_database) + suffix)
    journal.unlink(missing_ok=True)
    journal.symlink_to(outside)
    output = io.StringIO()
    with pytest.raises((OSError, ValueError)):
        masked_database(native_database, output, lambda text: text)
    assert output.getvalue() == ""


@pytest.mark.parametrize("missing_suffix", ["-wal", "-shm"])
def test_checkpoint_rejects_incomplete_wal_state(
    native_database: Path, missing_suffix: str
):
    """A real SQLite WAL pair must stay complete before a checkpoint is retained."""
    writer = sqlite3.connect(native_database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO trajectory_meta VALUES ('live-wal-state', '', 1, 0)"
        )
        writer.commit()
        wal = Path(str(native_database) + "-wal")
        shm = Path(str(native_database) + "-shm")
        assert wal.is_file()
        assert shm.is_file()

        Path(str(native_database) + missing_suffix).unlink()
        output = io.StringIO()
        with pytest.raises(ValueError, match="incomplete WAL state"):
            masked_database(native_database, output, lambda text: text)
        assert output.getvalue() == ""
    finally:
        writer.close()


async def test_trace_upload_rejects_database_swap_after_descriptor_check(
    native_database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A verified upload must not retain a replacement database outside HOME."""
    home, logs = tmp_path / "home", tmp_path / "logs"
    home.mkdir()
    logs.mkdir()
    source = home / native_database.name
    native_database.rename(source)
    outside = _outside_database(tmp_path / "outside.db")
    bucket = tmp_path / "bucket"
    store = LocalNamedObjectStore(bucket)
    open_write = store.open_write

    @contextmanager
    def swap_before_upload(name):
        """Replace the path after store_traces verifies its descriptor."""
        source.unlink()
        source.symlink_to(outside)
        with open_write(name) as target:
            yield target

    monkeypatch.setattr(store, "open_write", swap_before_upload)
    kept = await store_traces(
        uuid4(), home=home, logs=logs, globs=("*.db",), material=(), store=store
    )
    assert kept == 0
    assert all(not path.read_bytes() for path in bucket.rglob("*") if path.is_file())
