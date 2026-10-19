"""Native SQLite checkpoints with protobuf text masked before encoding."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import IO

FORMAT = "agy-sqlite-v1"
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
) -> Iterator[sqlite3.Connection]:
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
        with (
            closing(
                sqlite3.connect(f"{linked.as_uri()}?mode=ro", uri=True)
            ) as original,
            closing(sqlite3.connect(":memory:")) as snapshot,
        ):
            original.backup(snapshot)
            for suffix, expected in identities.items():
                if suffix and _identity_at(parent, source.name + suffix) != expected:
                    raise ValueError("Antigravity checkpoint journal changed")
            yield snapshot


def masked_database(
    source: Path,
    target: IO[str],
    mask: Callable[[str], str],
    *,
    identity: tuple[int, int] | None = None,
    directory: Path | None = None,
) -> None:
    """Snapshot checked WAL state in private scratch, then mask logical values."""
    with _snapshot(source, identity, directory) as snapshot:
        _validate(snapshot)
        for table, columns in SCHEMA.items():
            for row in snapshot.execute(f'SELECT rowid, * FROM "{table}"').fetchall():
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
                assignments = ",".join(f'"{column}"=?' for column in columns)
                snapshot.execute(
                    f'UPDATE "{table}" SET {assignments} WHERE rowid=?',
                    [*values, row[0]],
                )
        snapshot.commit()
        snapshot.execute("VACUUM")
        target.write(
            json.dumps(
                {
                    "format": FORMAT,
                    "data": base64.b64encode(snapshot.serialize()).decode(),
                }
            )
        )


def restore_database(path: Path) -> None:
    """Decode a retained masked checkpoint after validating its native schema."""
    envelope = json.loads(path.read_text())
    if envelope.get("format") != FORMAT:
        raise ValueError("Unsupported Antigravity checkpoint envelope")
    data = base64.b64decode(envelope["data"], validate=True)
    with sqlite3.connect(":memory:") as database:
        database.deserialize(data)
        _validate(database)
        if database.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Invalid Antigravity checkpoint database")
    path.write_bytes(data)
