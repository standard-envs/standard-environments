"""Native SQLite checkpoints with protobuf text masked before encoding."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Callable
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


def mask_payload(data: bytes, mask: Callable[[str], str], depth: int = 0) -> bytes:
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
                child = mask_payload(data[offset:end], mask, depth + 1)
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


def masked_database(source: Path, target: IO[str], mask: Callable[[str], str]) -> None:
    """Snapshot WAL state, mask logical values and discard obsolete SQLite pages."""
    with (
        sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True) as original,
        sqlite3.connect(":memory:") as snapshot,
    ):
        original.backup(snapshot)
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
