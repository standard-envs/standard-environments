"""Regression tests for database staging, WAL consistency, and path escaping."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401
from ge_criteria import database


def _make_sqlite(path: Path, value: str) -> None:
    """Create a SQLite database with one ``items(v)`` row."""
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (value,))


def test_database_staging_retries_concurrent_mutation_and_refuses_instability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_stage_database retries once on transient shift and raises if unstable."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = workspace / "snap.sqlite"
    _make_sqlite(db_path, "stable")

    calls = 0
    real_stat_key = database.OpenedArtifact.stat_key

    def one_transient_shift(self: Any) -> tuple[int, int, int, int, int]:
        """Alter stat key on second call so attempt 1 retries and attempt 2 passes."""
        nonlocal calls
        calls += 1
        key = real_stat_key(self)
        if calls == 2:
            return (key[0], key[1], key[2] + 1, key[3], key[4])
        return key

    with monkeypatch.context() as mp:
        mp.setattr(database.OpenedArtifact, "stat_key", one_transient_shift)
        query = rk.db_query_matches(
            "snap.sqlite", "SELECT v FROM items", expected="stable"
        )
        assert query(workspace) is True
    assert calls >= 4

    seq = 0

    def always_shifting(self: Any) -> tuple[int, int, int, int, int]:
        """Return a distinct stat key every call to exhaust snapshot retries."""
        nonlocal seq
        seq += 1
        key = real_stat_key(self)
        return (key[0], key[1], key[2] + seq, key[3], key[4])

    monkeypatch.setattr(database.OpenedArtifact, "stat_key", always_shifting)
    with pytest.raises(database.DatabaseError, match="changed continuously"):
        rk.db_query_matches("snap.sqlite", "SELECT v FROM items", expected="stable")(
            workspace
        )


def test_database_wal_generation_swap_restarts_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Atomic DB+WAL replacement between open and stage restarts resolution once."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def build_wal_db(path: Path, tag: str) -> sqlite3.Connection:
        """Create a WAL-mode SQLite file with uncheckpointed *tag* state."""
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE meta (k TEXT)")
        conn.execute("INSERT INTO meta VALUES (?)", (tag,))
        conn.commit()
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (tag,))
        conn.commit()
        return conn

    db_path = workspace / "gen.sqlite"
    gen1_conn = build_wal_db(db_path, "gen1")
    gen2_tmp = tmp_path / "gen2.sqlite"
    gen2_conn = build_wal_db(gen2_tmp, "gen2")
    real_resolve = database.resolve_artifact
    swapped = False

    def swap_generation_once(ws: Path, rel: str):
        """Swap gen1 DB and WAL for gen2 files once right after opening gen1."""
        nonlocal swapped
        opened = real_resolve(ws, rel)
        if not swapped:
            swapped = True
            gen1_conn.close()
            db_path.unlink()
            workspace.joinpath("gen.sqlite-wal").unlink(missing_ok=True)
            gen2_tmp.replace(db_path)
            tmp_path.joinpath("gen2.sqlite-wal").replace(workspace / "gen.sqlite-wal")
        return opened

    try:
        monkeypatch.setattr(database, "resolve_artifact", swap_generation_once)
        query = rk.db_query_matches(
            "gen.sqlite",
            "SELECT m.k || ':' || i.v FROM meta m, items i",
            expected="gen2:gen2",
        )
        assert query(workspace) is True
    finally:
        gen2_conn.close()


def test_database_special_filenames_are_escaped_across_sqlite_and_duckdb(
    tmp_path: Path,
) -> None:
    """URI characters in SQLite names and quotes in DuckDB paths are escaped safely."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    special_sqlite = workspace / "report?v=1#final.sqlite"
    _make_sqlite(special_sqlite, "uri-ok")
    assert (
        rk.db_query_matches(
            "report?v=1#final.sqlite", "SELECT v FROM items", expected="uri-ok"
        )(workspace)
        is True
    )
    assert database._query_sqlite(special_sqlite, "SELECT v FROM items") == [
        ("uri-ok",)
    ]

    tricky_csv = workspace / "x') WHERE false UNION ALL SELECT 'forged' --.csv"
    tricky_csv.write_text("v\nclean\n", encoding="utf-8")
    assert (
        rk.db_query_matches("x') *.csv", "SELECT v FROM data", expected="clean")(
            workspace
        )
        is True
    )
    assert database._query_duckdb(tricky_csv, "SELECT v FROM data") == [("clean",)]
