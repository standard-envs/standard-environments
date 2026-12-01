"""Regression tests for database staging, WAL consistency, and path escaping."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401
from ge_criteria import _sheets, database


def _make_sqlite(path: Path, value: str) -> None:
    """Create a SQLite database with one ``items(v)`` row."""
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (value,))


def test_database_staging_raises_on_concurrent_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_stage_database raises DatabaseError immediately if DB shifts mid-staging."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = workspace / "snap.sqlite"
    _make_sqlite(db_path, "stable")

    calls = 0
    real_stat_key = database.OpenedArtifact.stat_key

    def one_transient_shift(self: Any) -> tuple[int, int, int, int, int]:
        """Alter db_before stat_key once to force immediate DatabaseError."""
        nonlocal calls
        calls += 1
        key = real_stat_key(self)
        if calls == 1:
            return (key[0], key[1], key[2] + 1, key[3], key[4])
        return key

    monkeypatch.setattr(database.OpenedArtifact, "stat_key", one_transient_shift)
    with pytest.raises(database.DatabaseError, match="changed while staging"):
        rk.db_query_matches("snap.sqlite", "SELECT v FROM items", expected="stable")(
            workspace
        )
    assert calls >= 2


def test_database_wal_generation_swap_raises_on_first_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Atomic DB+WAL replacement during staging raises DatabaseError immediately."""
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
    resolve_calls = 0

    def swap_generation_once(ws: Path, rel: str):
        """Swap gen1 DB and WAL for gen2 files right after opening gen1."""
        nonlocal resolve_calls
        resolve_calls += 1
        opened = real_resolve(ws, rel)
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
            expected="gen1:gen1",
        )
        with pytest.raises(database.DatabaseError, match="changed while staging"):
            query(workspace)
        assert resolve_calls == 1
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


def test_duckdb_explicit_engine_preserves_catalog_basename(tmp_path: Path) -> None:
    """Explicit ``engine='duckdb'`` preserves basename so catalog queries resolve."""
    import duckdb

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = workspace / "warehouse.db"
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES ('duck-catalog')")
    finally:
        conn.close()

    assert (
        rk.db_query_matches(
            "warehouse.db",
            "SELECT v FROM warehouse.main.items",
            expected="duck-catalog",
            engine="duckdb",
        )(workspace)
        is True
    )


def test_transient_wal_symlink_before_copy_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient WAL symlink during initial stat propagates RefusedArtifact."""
    from ge_criteria._sheets import RefusedArtifact

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.wal"
    outside.write_bytes(b"outside")
    workspace.mkdir()
    db_path = workspace / "transient.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES ('stale')")
    conn_wal = sqlite3.connect(db_path)
    try:
        conn_wal.execute("PRAGMA wal_autocheckpoint=0")
        conn_wal.execute("UPDATE items SET v = 'fresh'")
        conn_wal.commit()
        wal_path = workspace / "transient.sqlite-wal"
        assert wal_path.exists()
        saved_wal = wal_path.read_bytes()

        real_open = database.open_verified_artifact
        symlink_hits = 0

        def transient_symlink_wal(ws: Path, path: Path, label: str) -> Any:
            """Expose a symlinked WAL during _stat_wal_key, then unlink it."""
            nonlocal symlink_hits
            if path == wal_path:
                symlink_hits += 1
                wal_path.unlink()
                wal_path.symlink_to(outside)
                try:
                    return real_open(ws, path, label)
                finally:
                    wal_path.unlink(missing_ok=True)
            return real_open(ws, path, label)

        monkeypatch.setattr(database, "open_verified_artifact", transient_symlink_wal)
        with pytest.raises(RefusedArtifact):
            database._query(
                workspace, "transient.sqlite", "SELECT v FROM items", "sqlite"
            )
        # Restore the real WAL before checking criterion-wrapper score.
        wal_path.write_bytes(saved_wal)
        query = rk.db_query_matches(
            "transient.sqlite", "SELECT v FROM items", expected="stale"
        )
        assert query(workspace) is False
        assert symlink_hits == 2
    finally:
        conn_wal.close()


def test_duckdb_data_file_ignores_sibling_wal_symlink(tmp_path: Path) -> None:
    """Bare data files ignore unrelated sibling ``.wal`` symlinks."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.wal"
    outside.write_bytes(b"outside")
    workspace.mkdir()
    (workspace / "data.csv").write_text("v\nok\n", encoding="utf-8")
    (workspace / "data.csv.wal").symlink_to(outside)

    assert (
        rk.db_query_matches("data.csv", "SELECT v FROM data", expected="ok")(workspace)
        is True
    )


def test_replaced_checkpointed_sqlite_without_wal_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replacing a SQLite file with a checkpointed WAL-less DB raises DatabaseError."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = workspace / "ckpt.sqlite"
    db_path.write_bytes(b"gen1")
    gen2 = tmp_path / "gen2.sqlite"
    gen2.write_bytes(b"gen2")

    real_resolve = database.resolve_artifact
    resolve_calls = 0

    def replace_after_open(ws: Path, rel: str):
        """Swap checkpointed DB after initial open so no -wal sidecar exists."""
        nonlocal resolve_calls
        resolve_calls += 1
        opened = real_resolve(ws, rel)
        gen2.replace(db_path)
        return opened

    monkeypatch.setattr(database, "resolve_artifact", replace_after_open)
    monkeypatch.setattr(
        database, "_query_sqlite", lambda *a, **kw: pytest.fail("query must not run")
    )
    with pytest.raises(database.DatabaseError, match="changed while staging"):
        rk.db_query_matches("ckpt.sqlite", "SELECT v FROM items", expected="stale")(
            workspace
        )
    assert resolve_calls == 1


@pytest.mark.parametrize(
    ("filename", "engine"),
    [("out.sqlite", "sqlite"), ("out.duckdb", "duckdb")],
)
def test_db_post_resolve_symlink_swap_refuses_redirect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    engine: str,
) -> None:
    """Replaced DB paths refuse symlink redirection before querying."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / f"outside_{filename}"
    workspace.mkdir()
    target = workspace / filename
    target.write_bytes(b"original")
    outside.write_bytes(b"borrowed")

    real_resolve = database.resolve_artifact

    def swap_after_resolve(ws: Path, rel: str):
        """Replace *target* with a symlink after initial resolve_artifact."""
        opened = real_resolve(ws, rel)
        if target.exists() and not target.is_symlink():
            target.unlink()
            target.symlink_to(outside)
        return opened

    monkeypatch.setattr(database, "resolve_artifact", swap_after_resolve)
    monkeypatch.setattr(
        database,
        f"_query_{engine}",
        lambda *a, **kw: pytest.fail("query must not run"),
    )
    with pytest.raises(_sheets.RefusedArtifact):
        database._query(workspace, filename, "SELECT v FROM items", engine)
