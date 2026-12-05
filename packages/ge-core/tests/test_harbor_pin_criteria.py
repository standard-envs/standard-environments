"""Pins for harbor-patches#113 (RewardKit built-in path refusals, STA-142)."""

from __future__ import annotations

import sqlite3
import struct
import zlib
from pathlib import Path

# Module scope: litellm takes ~2 s to import, so it loads at collection, not in a test.
# rewardkit names stay in each test, so a bad pin fails that test, not collection.
import litellm  # noqa: F401
import pytest


def _write_minimal_png(path: Path) -> None:
    """Write a valid 1x1 RGB PNG using stdlib only."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        """Frame one PNG chunk with its length and CRC."""
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x01\x02\x03")
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def test_pinned_rewardkit_builtins_refuse_symlinks_and_escapes(tmp_path: Path) -> None:
    """Installed stdlib RewardKit built-ins enforce refusals (harbor-patches#113)."""
    from rewardkit import criteria

    workspace = tmp_path / "workspace"
    reference = tmp_path / "tests" / "reference"
    in_ws_reference = workspace / "tests" / "reference"
    workspace.mkdir()
    reference.mkdir(parents=True)
    in_ws_reference.mkdir(parents=True)
    (workspace / "ok.txt").write_text("hello")
    (workspace / "ok2.txt").write_text("hello")
    (tmp_path / "outside.txt").write_text("hello")
    (reference / "secret.txt").write_text("hello")
    (in_ws_reference / "secret.txt").write_text("hello")
    (workspace / "link.txt").symlink_to(reference / "secret.txt")
    (workspace / "inside_link.txt").symlink_to(workspace / "ok.txt")
    (workspace / "dangling.txt").symlink_to(workspace / "missing.txt")
    (workspace / "loop_a").symlink_to(workspace / "loop_b")
    (workspace / "loop_b").symlink_to(workspace / "loop_a")
    (workspace / "adir").mkdir()

    (workspace / "ok.csv").write_text("a,b\n1,2\n")
    (reference / "secret.csv").write_text("a,b\n1,2\n")
    (workspace / "link.csv").symlink_to(reference / "secret.csv")

    (workspace / "ok.json").write_text('{"top": 1, "k": {"v": 1}}')
    (reference / "secret.json").write_text('{"top": 1, "k": {"v": 1}}')
    (workspace / "link.json").symlink_to(reference / "secret.json")

    for db_path in (workspace / "ok.db", reference / "secret.db"):
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE t (n INT)")
            conn.execute("INSERT INTO t VALUES (7)")
    (workspace / "link.db").symlink_to(reference / "secret.db")

    assert criteria.file_exists("ok.txt")(workspace) is True
    assert criteria.file_exists("link.txt")(workspace) is False
    assert criteria.file_exists("inside_link.txt")(workspace) is False
    assert criteria.file_exists("tests/reference/secret.txt")(workspace) is False
    assert criteria.file_exists("loop_a/out.txt")(workspace) is False
    assert criteria.file_exists("adir")(workspace) is False
    assert criteria.file_not_exists("missing.txt")(workspace) is True
    assert criteria.file_not_exists("dangling.txt")(workspace) is False

    assert criteria.file_contains("ok.txt", "hello")(workspace) is True
    assert criteria.file_contains("../outside.txt", "hello")(workspace) is False
    assert (
        criteria.file_contains("../tests/reference/secret.txt", "hello")(workspace)
        is False
    )
    assert criteria.file_contains_regex("ok.txt", "^hello$")(workspace) is True
    assert criteria.file_contains_regex("link.txt", "^hello$")(workspace) is False
    assert criteria.file_matches("ok.txt", "hello")(workspace) is True
    assert criteria.file_matches("inside_link.txt", "hello")(workspace) is False
    assert criteria.diff_ratio("ok.txt", "hello")(workspace) == 1.0
    assert criteria.diff_ratio("link.txt", "hello")(workspace) == 0.0
    assert criteria.files_equal("ok.txt", "ok2.txt")(workspace) is True
    assert criteria.files_equal("link.txt", "ok.txt")(workspace) is False
    assert criteria.files_equal("ok.txt", "inside_link.txt")(workspace) is False

    assert criteria.csv_cell_equals("ok.csv", 0, "b", "2")(workspace) is True
    assert criteria.csv_cell_equals("link.csv", 0, "b", "2")(workspace) is False
    assert (
        criteria.csv_cell_equals("../tests/reference/secret.csv", 0, "b", "2")(
            workspace
        )
        is False
    )

    assert criteria.json_key_equals("ok.json", "top", 1)(workspace) is True
    assert criteria.json_key_equals("link.json", "top", 1)(workspace) is False
    assert criteria.json_path_equals("ok.json", "k.v", 1)(workspace) is True
    assert criteria.json_path_equals("link.json", "k.v", 1)(workspace) is False

    assert (
        criteria.sqlite_query_equals("ok.db", "SELECT n FROM t", 7)(workspace) is True
    )
    assert (
        criteria.sqlite_query_equals("link.db", "SELECT n FROM t", 7)(workspace)
        is False
    )
    assert (
        criteria.sqlite_query_equals(
            "../tests/reference/secret.db", "SELECT n FROM t", 7
        )(workspace)
        is False
    )


def test_pinned_rewardkit_optional_extra_builtins_refuse_symlinks_and_escapes(
    tmp_path: Path,
) -> None:
    """Installed image and xlsx built-ins enforce refusals when extras exist."""
    pytest.importorskip("PIL")
    openpyxl = pytest.importorskip("openpyxl")
    from rewardkit import criteria

    workspace = tmp_path / "workspace"
    reference = tmp_path / "tests" / "reference"
    workspace.mkdir()
    reference.mkdir(parents=True)

    _write_minimal_png(workspace / "img.png")
    _write_minimal_png(reference / "expected.png")
    (workspace / "link.png").symlink_to(reference / "expected.png")

    wb = openpyxl.Workbook()
    assert wb.active is not None
    wb.active["A1"] = 42
    wb.save(workspace / "ok.xlsx")
    wb.save(reference / "secret.xlsx")
    (workspace / "link.xlsx").symlink_to(reference / "secret.xlsx")

    assert (
        criteria.image_similarity("img.png", str(reference / "expected.png"))(workspace)
        == 1.0
    )
    assert (
        criteria.image_similarity("link.png", str(reference / "expected.png"))(
            workspace
        )
        == 0.0
    )
    assert criteria.image_size_equals("img.png", 1, 1)(workspace) is True
    assert criteria.image_size_equals("link.png", 1, 1)(workspace) is False
    assert criteria.xlsx_cell_equals("ok.xlsx", "A1", 42)(workspace) is True
    assert criteria.xlsx_cell_equals("link.xlsx", "A1", 42)(workspace) is False
