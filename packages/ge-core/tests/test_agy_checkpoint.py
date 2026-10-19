"""Resume state remains valid after masking native SQLite and protobuf values."""

import base64
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from ge_core.agy_checkpoint import mask_payload, masked_database, restore_database
from ge_core.plugin_exec import _masked
from ge_core.plugin_session import _stage_checkpoint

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
SECRET = "synthetic-private-credential-12345"
DELETED_SECRET = "synthetic-deleted-credential-67890"


def _nested_text(value: str) -> bytes:
    """Encode a small nested string with a known integer sibling on the wire."""
    text = value.encode()
    inner = b"\x0a" + bytes([len(text)]) + text
    return b"\x08\x96\x01\x12" + bytes([len(inner)]) + inner


def _mask(value: str) -> str:
    """Use the runtime's credential masking for synthetic fixture material."""
    return _masked(value, (SECRET, DELETED_SECRET))


@pytest.mark.parametrize("nested", [False, True])
def test_checkpoint_refuses_credentials_that_are_valid_protobuf(nested: bool):
    """Wire syntax cannot distinguish a credential from three integer fields."""
    secret = "8oXg0e"
    payload = _nested_text(secret) if nested else secret.encode()
    with pytest.raises(ValueError, match="unmasked credential"):
        mask_payload(payload, lambda value: _masked(value, (secret,)))


def test_checkpoint_preserves_nontext_wire_values():
    """Unmatched integer and fixed-width values retain their original encodings."""
    payload = b"\x08\x96\x01\x11\xff\x00\x80\x01\x02\x03\x04\x05\x1d\xff\x00\x80\x01"
    assert mask_payload(payload, _mask) == payload
    assert mask_payload(b"8oXg0e", _mask) == b"8oXg0e"


@pytest.mark.parametrize("nested", [False, True])
def test_checkpoint_emits_no_envelope_for_ambiguous_credentials(
    native_database: Path, nested: bool
):
    """Ambiguous secrets refuse retention before any encoded database is written."""
    secret = "8oXg0e"
    payload = _nested_text(secret) if nested else secret.encode()
    with sqlite3.connect(native_database) as connection:
        connection.execute(
            "INSERT INTO steps (idx, step_payload) VALUES (1, ?)", (payload,)
        )
    target = io.StringIO()
    with pytest.raises(ValueError, match="unmasked credential"):
        masked_database(
            native_database, target, lambda value: _masked(value, (secret,))
        )
    assert target.getvalue() == ""
    with sqlite3.connect(native_database) as connection:
        assert connection.execute("SELECT step_payload FROM steps").fetchone() == (
            payload,
        )


@pytest.fixture
def native_database(tmp_path: Path) -> Path:
    """Create the measured native schema with no account or conversation data."""
    path = tmp_path / "conversation.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(NATIVE_SCHEMA)
    return path


def test_checkpoint_snapshots_wal_and_removes_obsolete_secret_pages(
    native_database: Path, tmp_path: Path
):
    """Mask live WAL state without mutating the source or retaining deleted bytes."""
    payload = _nested_text(SECRET)
    with sqlite3.connect(native_database) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA secure_delete=OFF")
        writer.execute(
            "INSERT INTO steps (idx, step_payload) VALUES (1, ?)",
            ((DELETED_SECRET * 200).encode(),),
        )
        writer.commit()
        writer.execute("DELETE FROM steps")
        writer.execute(
            "INSERT INTO steps (idx, step_payload) VALUES (2, ?)", (payload,)
        )
        writer.execute(
            "INSERT INTO gen_metadata (idx, data, size) VALUES (0, ?, ?)",
            (payload, len(payload)),
        )
        writer.execute(
            "INSERT INTO trajectory_meta VALUES ('thread-1', ?, 1, 0)", (SECRET,)
        )
        writer.commit()
        assert native_database.with_name(native_database.name + "-wal").is_file()
        inodes = {
            suffix: Path(str(native_database) + suffix).stat().st_ino
            for suffix in ("", "-wal", "-shm")
        }
        output = io.StringIO()
        masked_database(native_database, output, _mask, directory=tmp_path)
        assert writer.execute("SELECT step_payload FROM steps").fetchone() == (payload,)
        assert {
            suffix: Path(str(native_database) + suffix).stat().st_ino
            for suffix in inodes
        } == inodes
        assert not list(tmp_path.glob("agy-snapshot-*"))

    encoded = json.loads(output.getvalue())
    sqlite_bytes = base64.b64decode(encoded["data"], validate=True)
    assert SECRET.encode() not in sqlite_bytes
    assert DELETED_SECRET.encode() not in sqlite_bytes
    restored = tmp_path / "restored.db"
    restored.write_text(output.getvalue())
    restore_database(restored)
    expected = _nested_text(_mask(SECRET))
    with sqlite3.connect(restored) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT idx, step_payload FROM steps").fetchall() == [
            (2, expected)
        ]
        assert connection.execute("SELECT data, size FROM gen_metadata").fetchone() == (
            expected,
            len(expected),
        )
        assert connection.execute(
            "SELECT cascade_id FROM trajectory_meta"
        ).fetchone() == (_mask(SECRET),)


def test_checkpoint_reads_wal_from_another_process(
    native_database: Path, tmp_path: Path
):
    """Private hardlink aliases share live WAL locks with a separate native writer."""
    script = """
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA journal_mode=WAL')
connection.execute('PRAGMA wal_autocheckpoint=0')
connection.execute("INSERT INTO trajectory_meta VALUES ('writer-wal', ?, 1, 0)",
                   (sys.argv[2],))
connection.commit()
print('ready', flush=True)
sys.stdin.readline()
connection.close()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(native_database), SECRET],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as writer:
        try:
            assert writer.stdout is not None
            assert writer.stdout.readline().strip() == "ready"
            output = io.StringIO()
            masked_database(native_database, output, _mask, directory=tmp_path)
        finally:
            writer.communicate("\n", timeout=10)
    assert writer.returncode == 0
    restored = tmp_path / "restored.db"
    restored.write_text(output.getvalue())
    restore_database(restored)
    with sqlite3.connect(restored) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT * FROM trajectory_meta").fetchone() == (
            "writer-wal",
            _mask(SECRET),
            1,
            0,
        )


def test_checkpoint_preserves_null_generation_metadata(
    native_database: Path, tmp_path: Path
):
    """A missing optional protobuf blob keeps its native default size."""
    with sqlite3.connect(native_database) as connection:
        connection.execute(
            "INSERT INTO gen_metadata (idx, data, size) VALUES (1, NULL, 0)"
        )

    output = io.StringIO()
    masked_database(native_database, output, _mask)
    restored = tmp_path / "restored.db"
    restored.write_text(output.getvalue())
    restore_database(restored)
    with sqlite3.connect(restored) as connection:
        assert connection.execute(
            "SELECT data, size FROM gen_metadata WHERE idx=1"
        ).fetchone() == (None, 0)


@pytest.mark.parametrize(
    "change",
    ["CREATE TABLE extra (data blob)", "ALTER TABLE steps ADD COLUMN extra blob"],
)
def test_checkpoint_refuses_unknown_native_schema(native_database: Path, change: str):
    """Schema drift must fail before an unexamined state file is retained."""
    with sqlite3.connect(native_database) as connection:
        connection.execute(change)
    target = io.StringIO()
    with pytest.raises(ValueError, match="Unsupported Antigravity checkpoint"):
        masked_database(native_database, target, _mask)
    assert target.getvalue() == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"format": "unknown", "data": ""},
        {"format": "agy-sqlite-v1", "data": "not base64!"},
        {"format": "agy-sqlite-v1", "data": "bm90IHNxbGl0ZQ=="},
    ],
)
def test_restore_rejects_invalid_envelopes_without_overwriting(
    tmp_path: Path, payload: dict[str, str]
):
    """A refused checkpoint remains intact for diagnosis or a later retry."""
    path = tmp_path / "state.db"
    original = json.dumps(payload)
    path.write_text(original)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        restore_database(path)
    assert path.read_text() == original


def test_staged_checkpoint_keeps_resume_state_out_of_atif(
    native_database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Resume artifacts declare their encoding and restore masked native state."""
    home = tmp_path / "home"
    source = home / ".gemini/antigravity-cli/conversations/thread.db"
    source.parent.mkdir(parents=True)
    native_database.rename(source)
    with sqlite3.connect(source) as connection:
        connection.execute(
            "INSERT INTO steps (idx, step_payload) VALUES (1, ?)",
            (_nested_text(SECRET),),
        )
    converter = Mock()
    monkeypatch.setattr(
        "ge_core.plugin_session._converter", Mock(return_value=converter)
    )
    kept = tmp_path / "kept"
    artifacts = _stage_checkpoint(
        kept, home, tmp_path, "antigravity-cli", "antigravity/gemini-4-argon", (SECRET,)
    )
    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact["format"] == "native"
    assert artifact["encoding"] == "agy-sqlite-v1"
    assert artifact["atif_status"] == "unavailable"
    converter.assert_not_called()
    retained = kept / artifact["path"]
    assert artifact["size_bytes"] == retained.stat().st_size
    restore_database(retained)
    with sqlite3.connect(retained) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT step_payload FROM steps").fetchone() == (
            _nested_text(_mask(SECRET)),
        )
