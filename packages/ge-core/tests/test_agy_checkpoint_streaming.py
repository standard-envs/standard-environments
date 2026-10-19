"""Native checkpoints stream whole databases while masking one logical row at a time."""

import base64
import io
import json
import sqlite3
from pathlib import Path

import pytest
from test_agy_checkpoint import DELETED_SECRET, NATIVE_SCHEMA, SECRET, _mask

from ge_core import agy_checkpoint as checkpoint


def _message(text: str) -> bytes:
    """Encode fixture text as a native protobuf length-delimited field."""
    data = text.encode()
    size, length = len(data), bytearray()
    while size > 127:
        length.append((size & 127) | 128)
        size >>= 7
    length.append(size)
    return b"\x0a" + bytes(length) + data


class _StreamingCursor(sqlite3.Cursor):
    """Reject collecting an entire table instead of iterating its rows."""

    def fetchall(self):
        """Refuse a table-sized Python allocation during checkpoint masking."""
        raise AssertionError("checkpoint must iterate its cursor")


class _StreamingDatabase(sqlite3.Connection):
    """Reject complete in-memory SQLite representations in either codec direction."""

    def execute(self, sql, parameters=()):
        """Use a cursor that exposes whole-table materialization attempts."""
        return self.cursor(factory=_StreamingCursor).execute(sql, parameters)

    def serialize(self, *args, **kwargs):
        """Refuse serialization of the complete native database."""
        raise AssertionError("checkpoint must stream the database file")

    def deserialize(self, *args, **kwargs):
        """Refuse restoration of the complete native database from a bytes object."""
        raise AssertionError("checkpoint must decode to a private database file")


class _BoundedWriter:
    """Write a retained envelope without accepting a complete encoded database."""

    def __init__(self, stream):
        """Keep only the real file handle and the observed maximum write size."""
        self.stream, self.largest = stream, 0

    def write(self, data):
        """Assert bounded output writes while preserving the actual wire artifact."""
        self.largest = max(self.largest, len(data))
        assert len(data) <= 65536
        return self.stream.write(data)


class _BoundedReader:
    """Refuse unbounded envelope or database reads while forwarding file operations."""

    def __init__(self, stream):
        """Wrap an existing opened file without changing its contents or ownership."""
        self.stream = stream

    def read(self, size=-1):
        """Require explicit bounded chunks for every codec input read."""
        assert 0 <= size <= 65536
        return self.stream.read(size)

    def __enter__(self):
        """Retain the underlying context manager's file lifetime."""
        self.stream.__enter__()
        return self

    def __exit__(self, *args):
        """Close the original stream on both success and failure."""
        return self.stream.__exit__(*args)


def test_checkpoint_streams_disk_snapshot_and_restore(tmp_path, monkeypatch):
    """Many native rows roundtrip without whole-table or whole-database copies."""
    native, retained = tmp_path / "native.db", tmp_path / "retained.db"
    text = "ordinary native conversation text " * 1000 + SECRET
    payload, expected = _message(text), _message(_mask(text))
    with sqlite3.connect(native) as database:
        database.executescript(NATIVE_SCHEMA)
        database.execute("PRAGMA secure_delete=OFF")
        database.execute(
            "INSERT INTO steps (idx, step_payload) VALUES (999, ?)",
            ((DELETED_SECRET * 2000).encode(),),
        )
        database.commit()
        database.execute("DELETE FROM steps")
        database.executemany(
            "INSERT INTO steps (idx, step_payload) VALUES (?, ?)",
            ((idx, payload) for idx in range(80)),
        )
        database.execute(
            "INSERT INTO gen_metadata (idx, data, size) VALUES (1, ?, ?)",
            (payload, len(payload)),
        )
        database.execute("INSERT INTO gen_metadata (idx) VALUES (2)")

    connect, path_open = sqlite3.connect, Path.open
    encode, decode = base64.b64encode, base64.b64decode

    def disk_connect(database, *args, **kwargs):
        """Require SQLite's snapshot and validation state to stay on disk."""
        assert database != ":memory:"
        return connect(database, *args, factory=_StreamingDatabase, **kwargs)

    def bounded_open(path, mode="r", *args, **kwargs):
        """Check codec file inputs without capping the native artifact's total size."""
        stream = path_open(path, mode, *args, **kwargs)
        return _BoundedReader(stream) if mode in ("r", "rb") else stream

    def bounded_encode(data, *args, **kwargs):
        """Prevent creating the complete base64 envelope before writing it."""
        assert len(data) <= 65536
        return encode(data, *args, **kwargs)

    def bounded_decode(data, *args, **kwargs):
        """Prevent moving the complete base64 allocation into restoration."""
        assert len(data) <= 65536
        return decode(data, *args, **kwargs)

    with monkeypatch.context() as guarded:
        guarded.setattr(sqlite3, "connect", disk_connect)
        guarded.setattr(Path, "open", bounded_open)
        guarded.setattr(base64, "b64encode", bounded_encode)
        guarded.setattr(base64, "b64decode", bounded_decode)
        with retained.open("w") as stream:
            target = _BoundedWriter(stream)
            checkpoint.masked_database(native, target, _mask, directory=tmp_path)
        assert target.largest > 0
        assert retained.stat().st_size > 2_000_000
        checkpoint.restore_database(retained)

    with sqlite3.connect(retained) as database:
        assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert database.execute("SELECT COUNT(*) FROM steps").fetchone() == (80,)
        assert all(
            row == (expected,)
            for row in database.execute("SELECT step_payload FROM steps")
        )
        assert database.execute(
            "SELECT data, size FROM gen_metadata ORDER BY idx"
        ).fetchall() == [(expected, len(expected)), (None, 0)]
    with sqlite3.connect(native) as database:
        assert database.execute(
            "SELECT step_payload FROM steps LIMIT 1"
        ).fetchone() == (payload,)
    assert SECRET.encode() not in retained.read_bytes()
    assert DELETED_SECRET.encode() not in retained.read_bytes()
    assert not list(tmp_path.glob("agy-snapshot-*"))
    assert not list(tmp_path.glob("agy-restore-*"))


@pytest.mark.parametrize("chunk_size", [1, 2, 5, 7, 31])
def test_checkpoint_base64_crosses_chunk_boundaries(tmp_path, monkeypatch, chunk_size):
    """SQLite pages survive base64 padding and JSON escapes across tiny input chunks."""
    native, retained = tmp_path / "native.db", tmp_path / "retained.db"
    with sqlite3.connect(native) as database:
        database.executescript(NATIVE_SCHEMA)
        database.execute(
            "INSERT INTO trajectory_meta VALUES ('native-thread', ?, 1, 0)", (SECRET,)
        )
    monkeypatch.setattr(checkpoint, "_CHUNK_SIZE", chunk_size)
    envelope = io.StringIO()
    checkpoint.masked_database(native, envelope, _mask, directory=tmp_path)
    content = json.loads(envelope.getvalue())
    decoded = base64.b64decode(content["data"], validate=True)
    assert decoded.startswith(b"SQLite format 3\x00")
    # Prior v1 JSON objects may reorder fields, add whitespace, or escape ASCII.
    escaped = content["data"].replace("A", "\\u0041").replace("/", "\\/")
    retained.write_text(
        '{\n "data" : "' + escaped + '",\n "format" : "agy-sqlite-v1"\n}\n'
    )
    checkpoint.restore_database(retained)
    assert retained.read_bytes() == decoded
    with sqlite3.connect(retained) as database:
        assert database.execute(
            "SELECT cascade_id FROM trajectory_meta"
        ).fetchone() == (_mask(SECRET),)


@pytest.mark.parametrize(
    "envelope",
    [
        '{"format":"agy-sqlite-v1","data":"AAAA","data":"AAAA"}',
        '{"format":"agy-sqlite-v1","data":"AAAA"} trailing',
        '{"format":"agy-sqlite-v1","data":"AAAA=AAA"}',
        '{"format":"agy-sqlite-v1","data":"AA==AAAA"}',
        '{"format":"agy-sqlite-v1","data":"AA==","extra":"ignored"}',
        '{"data":"AAAA"}',
        '{"format":"agy-sqlite-v1","data":"\\uZZZZ"}',
        '{"format":"agy-sqlite-v1","data":"AAAA\n"}',
    ],
)
def test_streaming_restore_preserves_invalid_envelope(tmp_path, monkeypatch, envelope):
    """Invalid envelopes retain their original bytes and clean scratch state."""
    monkeypatch.setattr(checkpoint, "_CHUNK_SIZE", 5)
    path = tmp_path / "retained.db"
    path.write_text(envelope)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        checkpoint.restore_database(path)
    assert path.read_text() == envelope
    assert not list(tmp_path.glob("agy-restore-*"))
