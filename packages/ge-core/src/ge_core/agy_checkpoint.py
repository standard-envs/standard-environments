"""Native SQLite checkpoints rebuilt with trusted schema and masked protobuf text."""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import IO

FORMAT = "agy-sqlite-v1"
_CHUNK_SIZE = 48 * 1024
_STRING_SPECIAL = re.compile(r'["\\\x00-\x1f]')
# Measured from an isolated AGY 1.4.2 conversation, without retaining its contents.
NATIVE_SCHEMA = """
CREATE TABLE battle_mode_infos (idx integer, data blob, PRIMARY KEY (idx));
CREATE TABLE executor_metadata (idx integer, data blob, PRIMARY KEY (idx));
CREATE TABLE gen_metadata (idx integer, data blob,
    size integer NOT NULL DEFAULT 0, PRIMARY KEY (idx));
CREATE TABLE parent_references (idx integer, data blob, PRIMARY KEY (idx));
CREATE TABLE steps (idx integer, step_type integer NOT NULL DEFAULT 0,
    status integer NOT NULL DEFAULT 0,
    has_subtrajectory numeric NOT NULL DEFAULT false, metadata blob,
    error_details blob, permissions blob, task_details blob, render_info blob,
    step_payload blob, step_format integer NOT NULL DEFAULT 0, PRIMARY KEY (idx));
CREATE TABLE trajectory_meta (trajectory_id text, cascade_id text,
    trajectory_type integer, source integer, PRIMARY KEY (trajectory_id));
CREATE TABLE trajectory_metadata_blob (id text DEFAULT "main", data blob,
    PRIMARY KEY (id));
"""
SCHEMA = {
    "trajectory_meta": ("trajectory_id", "cascade_id", "trajectory_type", "source"),
    "steps": (
        "idx",
        "step_type",
        "status",
        "has_subtrajectory",
        "metadata",
        "error_details",
        "permissions",
        "task_details",
        "render_info",
        "step_payload",
        "step_format",
    ),
    "gen_metadata": ("idx", "data", "size"),
    "executor_metadata": ("idx", "data"),
    "parent_references": ("idx", "data"),
    "trajectory_metadata_blob": ("id", "data"),
    "battle_mode_infos": ("idx", "data"),
}


def _varint(data: bytes, offset: int) -> tuple[int, int]:
    """Read one bounded protobuf varint, rejecting invalid encodings."""
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            break
        byte, offset = data[offset], offset + 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid protobuf varint")


def _encode(value: int) -> bytes:
    """Encode a protobuf tag or byte length after masking a text field."""
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _mask_payload(data: bytes, mask: Callable[[str], str], depth: int) -> bytes:
    """Walk protobuf wire fields; mask leaf text and rebuild changed string lengths."""
    if depth > 64:
        raise ValueError("Antigravity checkpoint nesting exceeds its limit")
    output = bytearray()
    offset = 0
    try:
        while offset < len(data):
            start = offset
            tag, offset = _varint(data, offset)
            if not tag >> 3:
                raise ValueError("Invalid protobuf field")
            wire = tag & 7
            if wire == 0:
                _, offset = _varint(data, offset)
            elif wire in (1, 5):
                offset += 8 if wire == 1 else 4
            elif wire == 2:
                length, offset = _varint(data, offset)
                end = offset + length
                if end > len(data):
                    raise ValueError("Truncated protobuf field")
                child = _mask_payload(data[offset:end], mask, depth + 1)
                output += _encode(tag) + _encode(len(child)) + child
                offset = end
                continue
            else:
                raise ValueError("Unsupported protobuf wire type")
            if offset > len(data):
                raise ValueError("Truncated protobuf value")
            output += data[start:offset]
        return bytes(output)
    except ValueError:
        return mask(data.decode("utf-8", errors="surrogateescape")).encode(
            "utf-8", errors="surrogateescape"
        )


def mask_payload(data: bytes, mask: Callable[[str], str], depth: int = 0) -> bytes:
    """Rebuild masked wire lengths and refuse credentials in ambiguous wire bytes."""
    output = _mask_payload(data, mask, depth)
    text = output.decode("utf-8", errors="surrogateescape")
    # Valid wire syntax does not establish whether bytes are text or a message.
    if mask(text) != text:
        raise ValueError("Antigravity checkpoint retains an unmasked credential")
    return output


def _validate(database: sqlite3.Connection) -> None:
    """Fail closed on tables or columns outside the measured 1.4.2 state schema."""
    if database.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view') LIMIT 1"
    ).fetchone():
        raise ValueError("Unsupported Antigravity checkpoint schema objects")
    tables = {
        row[0]
        for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if tables != set(SCHEMA):
        raise ValueError("Unsupported Antigravity checkpoint tables")
    for table, columns in SCHEMA.items():
        actual = tuple(
            row[1] for row in database.execute(f'PRAGMA table_info("{table}")')
        )
        if actual != columns:
            raise ValueError("Unsupported Antigravity checkpoint columns")


@contextmanager
def _parent_descriptor(source: Path) -> Iterator[int]:
    """Pin the source directory without following a symlink in any path component."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(source.anchor, flags)
    try:
        for component in source.parts[1:-1]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _identity_at(parent: int, name: str) -> tuple[int, int] | None:
    """Read a directory-relative identity without following a replaced filename."""
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _link_checked(
    parent: int, name: str, destination: Path, identity: tuple[int, int]
) -> None:
    """Pin a verified regular inode and reject a filename swap during hardlinking."""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with closing(os.fdopen(os.open(name, flags, dir_fd=parent), "rb")) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
            raise ValueError("Antigravity checkpoint file changed")
        os.link(name, destination, src_dir_fd=parent, follow_symlinks=False)
        linked = destination.lstat()
        if (
            not stat.S_ISREG(linked.st_mode)
            or (
                linked.st_dev,
                linked.st_ino,
            )
            != identity
        ):
            raise ValueError("Antigravity checkpoint file changed during linking")


@contextmanager
def _snapshot(
    source: Path, identity: tuple[int, int] | None, directory: Path | None
) -> Iterator[tuple[sqlite3.Connection, Path]]:
    """Let SQLite read only checked private aliases of the database and its journals."""
    source = source.absolute()
    with (
        _parent_descriptor(source) as parent,
        tempfile.TemporaryDirectory(prefix="agy-snapshot-", dir=directory) as temporary,
    ):
        identities = {
            suffix: _identity_at(parent, source.name + suffix)
            for suffix in ("", "-wal", "-shm", "-journal")
        }
        if identities[""] is None or (
            identity is not None and identities[""] != identity
        ):
            raise ValueError("Antigravity checkpoint is not the checked file")
        if (identities["-wal"] is None) != (identities["-shm"] is None):
            raise ValueError("Antigravity checkpoint has incomplete WAL state")
        linked = Path(temporary) / "snapshot.db"
        for suffix, expected in identities.items():
            if expected is not None:
                _link_checked(
                    parent, source.name + suffix, Path(str(linked) + suffix), expected
                )
        snapshot_path = Path(temporary) / "native.db"
        with (
            closing(
                sqlite3.connect(f"{linked.as_uri()}?mode=ro", uri=True)
            ) as original,
            closing(sqlite3.connect(snapshot_path)) as snapshot,
        ):
            snapshot.execute("PRAGMA temp_store=FILE")
            original.backup(snapshot, pages=128)
            snapshot.execute("PRAGMA journal_mode=DELETE")
            for suffix, expected in identities.items():
                if suffix and _identity_at(parent, source.name + suffix) != expected:
                    raise ValueError("Antigravity checkpoint journal changed")
            yield snapshot, snapshot_path


def _write_envelope(database: Path, target: IO[str]) -> None:
    """Encode the compacted database with bounded base64 writes and carry bytes."""
    target.write('{"format": "' + FORMAT + '", "data": "')
    carry = b""
    with database.open("rb") as source:
        while chunk := source.read(_CHUNK_SIZE):
            data = carry + chunk
            end = len(data) - len(data) % 3
            target.write(base64.b64encode(data[:end]).decode("ascii"))
            carry = data[end:]
    if carry:
        target.write(base64.b64encode(carry).decode("ascii"))
    target.write('"}')


def masked_database(
    source: Path,
    target: IO[str],
    mask: Callable[[str], str],
    *,
    identity: tuple[int, int] | None = None,
    directory: Path | None = None,
) -> None:
    """Stream masked rows into measured native tables without copying source schema."""
    with _snapshot(source, identity, directory) as (snapshot, snapshot_path):
        _validate(snapshot)
        retained_path = snapshot_path.with_name("retained.db")
        with closing(sqlite3.connect(retained_path)) as retained:
            retained.execute("PRAGMA temp_store=FILE")
            retained.executescript(NATIVE_SCHEMA)
            for table, columns in SCHEMA.items():
                names = ",".join(f'"{column}"' for column in columns)
                placeholders = ",".join("?" for _ in range(len(columns) + 1))
                for row in snapshot.execute(f'SELECT rowid, {names} FROM "{table}"'):
                    values = [
                        mask_payload(value, mask)
                        if isinstance(value, bytes)
                        else mask(value)
                        if isinstance(value, str)
                        else value
                        for value in row[1:]
                    ]
                    # Protobuf sizes describe the masked bytes.
                    if table == "gen_metadata":
                        data = values[columns.index("data")]
                        if data is not None:
                            values[columns.index("size")] = len(data)
                    retained.execute(
                        f'INSERT INTO "{table}" (rowid,{names}) '
                        f"VALUES ({placeholders})",
                        [row[0], *values],
                    )
            retained.commit()
        _write_envelope(retained_path, target)


class _EnvelopeReader:
    """Read the v1 object's two string fields without materializing its data value."""

    def __init__(self, source: IO[str]) -> None:
        """Keep a bounded read buffer for JSON punctuation and string chunks."""
        self.source = source
        self.buffer = ""

    def peek(self) -> str:
        """Refill at most one chunk and return the next character or EOF."""
        if not self.buffer:
            self.buffer = self.source.read(_CHUNK_SIZE)
        return self.buffer[:1]

    def take(self, size: int) -> str:
        """Consume a short token, including escape sequences split across reads."""
        result = ""
        while len(result) < size and self.peek():
            end = min(size - len(result), len(self.buffer))
            result += self.buffer[:end]
            self.buffer = self.buffer[end:]
        if len(result) != size:
            raise ValueError("Truncated Antigravity checkpoint envelope")
        return result

    def whitespace(self) -> None:
        """Skip only the four whitespace characters permitted by JSON."""
        while (character := self.peek()) and character in " \t\r\n":
            self.take(1)

    def expect(self, token: str) -> None:
        """Require one JSON delimiter after optional whitespace."""
        self.whitespace()
        if self.take(1) != token:
            raise ValueError("Invalid Antigravity checkpoint envelope")

    def string(self) -> Iterator[str]:
        """Yield decoded JSON string pieces, validating escapes with the stdlib."""
        self.expect('"')
        while self.peek():
            match = _STRING_SPECIAL.search(self.buffer)
            if match is None:
                chunk, self.buffer = self.buffer, ""
                yield chunk
                continue
            end = match.start()
            if end:
                yield self.buffer[:end]
                self.buffer = self.buffer[end:]
            character = self.take(1)
            if character == '"':
                return
            if character != "\\":
                raise ValueError("Invalid Antigravity checkpoint JSON string")
            escape = character + self.take(1)
            if escape == "\\u":
                escape += self.take(4)
            yield json.loads('"' + escape + '"')
        raise ValueError("Truncated Antigravity checkpoint JSON string")

    def metadata(self) -> str:
        """Read a bounded field name or format identifier, never native state."""
        value = ""
        for chunk in self.string():
            value += chunk
            if len(value) > 64:
                raise ValueError("Unsupported Antigravity checkpoint envelope field")
        return value


def _decode_data(chunks: Iterator[str], target: IO[bytes]) -> None:
    """Decode full base64 groups while retaining only a final padded group."""
    carry = b""
    for chunk in chunks:
        try:
            data = carry + chunk.encode("ascii")
        except UnicodeEncodeError as error:
            raise ValueError("Invalid Antigravity checkpoint base64") from error
        padding = data.find(b"=")
        end = len(data) // 4 * 4 if padding < 0 else padding // 4 * 4
        target.write(base64.b64decode(data[:end], validate=True))
        carry = data[end:]
        if len(carry) > 4:
            raise ValueError("Invalid Antigravity checkpoint base64 padding")
    target.write(base64.b64decode(carry, validate=True))


def _read_envelope(source: IO[str], target: IO[bytes]) -> None:
    """Accept exactly the v1 format/data fields in either order with JSON whitespace."""
    reader, fields = _EnvelopeReader(source), set()
    reader.expect("{")
    while True:
        key = reader.metadata()
        if key in fields or key not in {"format", "data"}:
            raise ValueError("Unsupported Antigravity checkpoint envelope field")
        fields.add(key)
        reader.expect(":")
        if key == "data":
            _decode_data(reader.string(), target)
        elif reader.metadata() != FORMAT:
            raise ValueError("Unsupported Antigravity checkpoint envelope")
        reader.whitespace()
        separator = reader.take(1)
        if separator == "}":
            break
        if separator != ",":
            raise ValueError("Invalid Antigravity checkpoint envelope")
    reader.whitespace()
    if fields != {"format", "data"} or reader.peek():
        raise ValueError("Invalid Antigravity checkpoint envelope")


def restore_database(path: Path) -> None:
    """Stream to private disk state and replace the envelope only after validation."""
    with tempfile.TemporaryDirectory(prefix="agy-restore-", dir=path.parent) as scratch:
        decoded = Path(scratch) / "native.db"
        with path.open(encoding="utf-8") as source, decoded.open("wb") as target:
            _read_envelope(source, target)
        with closing(sqlite3.connect(decoded)) as database:
            _validate(database)
            if database.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("Invalid Antigravity checkpoint database")
        decoded.chmod(stat.S_IMODE(path.stat().st_mode))
        decoded.replace(path)
