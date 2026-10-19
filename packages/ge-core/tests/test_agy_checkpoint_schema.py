"""Retained checkpoints never copy arbitrary source SQLite schema text."""

import base64
import io
import json
import sqlite3
from pathlib import Path

import pytest
from test_agy_checkpoint import NATIVE_SCHEMA, SECRET, _mask

from ge_core.agy_checkpoint import masked_database, restore_database

SCHEMA_SECRET = "unregistered-schema-credential-0123"


@pytest.mark.parametrize(
    "change",
    [
        'id text DEFAULT "main"',
        "CHECK ('SCHEMA_SECRET' != '')",
        "/* SCHEMA_SECRET */",
        'CREATE INDEX "SCHEMA_SECRET" ON steps(status);',
        "CREATE INDEX extra ON steps((status || 'SCHEMA_SECRET'));",
        'CONSTRAINT "SCHEMA_SECRET" UNIQUE(cascade_id)',
    ],
)
def test_checkpoint_rebuilds_schema_without_source_credentials(
    tmp_path: Path, change: str
):
    """Defaults, constraints, comments and indexes cannot retain arbitrary secrets."""
    native, restored = tmp_path / "native.db", tmp_path / "restored.db"
    if change.startswith("id text"):
        schema = NATIVE_SCHEMA.replace(change, f"id text DEFAULT '{SCHEMA_SECRET}'")
    elif change.startswith("CREATE INDEX"):
        schema = NATIVE_SCHEMA + change.replace("SCHEMA_SECRET", SCHEMA_SECRET)
    else:
        addition = change.replace("SCHEMA_SECRET", SCHEMA_SECRET)
        if change.startswith(("CHECK", "CONSTRAINT")):
            addition = ", " + addition
        schema = NATIVE_SCHEMA.replace(
            "PRIMARY KEY (trajectory_id)", f"PRIMARY KEY (trajectory_id) {addition}"
        )
    with sqlite3.connect(native) as database:
        database.executescript(schema)
        database.execute(
            "INSERT INTO trajectory_meta (rowid, trajectory_id, cascade_id) "
            "VALUES (42, 'native-thread', ?)",
            (SECRET,),
        )
    output = io.StringIO()
    masked_database(native, output, _mask, directory=tmp_path)
    retained = base64.b64decode(json.loads(output.getvalue())["data"], validate=True)
    assert SECRET.encode() not in retained
    assert SCHEMA_SECRET.encode() not in retained
    restored.write_text(output.getvalue())
    restore_database(restored)
    with sqlite3.connect(restored) as database:
        assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert database.execute(
            "SELECT rowid, trajectory_id, cascade_id FROM trajectory_meta"
        ).fetchone() == (42, "native-thread", _mask(SECRET))
        assert database.execute(
            "SELECT name FROM sqlite_master WHERE type='index' ORDER BY name"
        ).fetchall() == [
            ("sqlite_autoindex_trajectory_meta_1",),
            ("sqlite_autoindex_trajectory_metadata_blob_1",),
        ]
        assert database.execute(
            "PRAGMA table_info(trajectory_metadata_blob)"
        ).fetchall() == [
            (0, "id", "TEXT", 0, '"main"', 1),
            (1, "data", "BLOB", 0, None, 0),
        ]
        assert database.execute("PRAGMA table_info(gen_metadata)").fetchall() == [
            (0, "idx", "INTEGER", 0, None, 1),
            (1, "data", "BLOB", 0, None, 0),
            (2, "size", "INTEGER", 1, "0", 0),
        ]
        assert all(
            SCHEMA_SECRET not in (sql or "")
            for (sql,) in database.execute("SELECT sql FROM sqlite_master")
        )
