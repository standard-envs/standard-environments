"""Regression tests closing check-then-open races across ge_criteria (STA-147)."""

from __future__ import annotations

import sqlite3
import struct
import zlib
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import openpyxl
import pytest
import rewardkit as rk
from docx import Document

import ge_criteria  # noqa: F401
from ge_criteria import _sheets, database, documents, images, structured, verifier


def _write_png(path: Path, rgb: tuple[int, int, int]) -> None:
    """Write a minimal 1x1 RGB PNG with the given pixel color."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        """Frame one PNG chunk with length and CRC."""
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes((0, *rgb)))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def _swap_after_refusal_check(
    monkeypatch: pytest.MonkeyPatch, target: Path, outside: Path
) -> None:
    """Replace *target* with a symlink to *outside* right after ``artifact_refusal``."""
    real_refusal = _sheets.artifact_refusal

    def wrapped(path: Path, workspace: Path) -> str | None:
        """Swap target for symlink after refusal check."""
        reason = real_refusal(path, workspace)
        if path == target and target.exists() and not target.is_symlink():
            target.unlink()
            target.symlink_to(outside)
        return reason

    monkeypatch.setattr(_sheets, "artifact_refusal", wrapped)


def _swap_after_resolve(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    target: Path,
    outside: Path,
) -> None:
    """Replace *target* with a symlink to *outside* right after ``resolve_artifact``."""
    real_resolve = module.resolve_artifact

    def wrapped(workspace: Path, rel: str):
        """Swap target for symlink after resolve_artifact."""
        opened = real_resolve(workspace, rel)
        if target.exists() and not target.is_symlink():
            target.unlink()
            target.symlink_to(outside)
        return opened

    monkeypatch.setattr(module, "resolve_artifact", wrapped)


def _make_xlsx(path: Path, value: str) -> None:
    """Create a minimal ``.xlsx`` workbook with *value* in cell ``A1``."""
    wb = openpyxl.Workbook()
    assert wb.active is not None
    wb.active["A1"] = value
    wb.save(path)


def _make_xls_html(path: Path, value: str) -> None:
    """Create a minimal HTML-backed ``.xls`` table containing *value*."""
    path.write_text(f"<table><tr><td>{value}</td></tr></table>", encoding="utf-8")


def _make_docx(path: Path, text: str) -> None:
    """Create a minimal ``.docx`` document with one paragraph of *text*."""
    doc = Document()
    doc.add_paragraph(text)
    doc.save(str(path))


def _make_sqlite(path: Path, value: str) -> None:
    """Create a SQLite database with one ``items(v)`` row."""
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (value,))


def _make_duckdb(path: Path, value: str) -> None:
    """Create a DuckDB database with one ``items(v)`` row."""
    conn = duckdb.connect(str(path))
    try:
        conn.execute("CREATE TABLE items (v VARCHAR)")
        conn.execute("INSERT INTO items VALUES (?)", [value])
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("filename", "writer", "check"),
    [
        (
            "out.csv",
            lambda p, v: p.write_text(f"{v}\n", encoding="utf-8"),
            lambda: rk.sheet_cell_matches("out.csv", "A1", expected="original"),
        ),
        (
            "out.xlsx",
            _make_xlsx,
            lambda: rk.sheet_cell_matches("out.xlsx", "A1", expected="original"),
        ),
        (
            "out.xls",
            _make_xls_html,
            lambda: rk.sheet_cell_matches("out.xls", "A1", expected="original"),
        ),
        (
            "out.sqlite",
            _make_sqlite,
            lambda: rk.db_query_matches(
                "out.sqlite", "SELECT v FROM items", expected="original"
            ),
        ),
        (
            "out.duckdb",
            _make_duckdb,
            lambda: rk.db_query_matches(
                "out.duckdb", "SELECT v FROM items", expected="original"
            ),
        ),
        (
            "out.txt",
            lambda p, v: p.write_text(v, encoding="utf-8"),
            lambda: rk.document_text_matches("out.txt", expected="original"),
        ),
        (
            "out.docx",
            _make_docx,
            lambda: rk.document_text_matches("out.docx", expected="original"),
        ),
        (
            "out.json",
            lambda p, v: p.write_text(f'{{"v": "{v}"}}', encoding="utf-8"),
            lambda: rk.json_query_matches("out.json", "$.v", expected="original"),
        ),
        (
            "out.ics",
            lambda p, v: p.write_text(
                f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nSUMMARY:{v}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
                encoding="utf-8",
            ),
            lambda: rk.ical_event_matches("out.ics", "SUMMARY", expected="original"),
        ),
    ],
)
def test_readers_keep_original_bytes_when_swapped_after_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    writer: Callable[[Path, str], None],
    check: Callable[[], Any],
) -> None:
    """Post-resolve symlink swaps cannot redirect any reader to an outside file."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / f"outside_{filename}"
    workspace.mkdir()
    target = workspace / filename
    writer(target, "original")
    writer(outside, "borrowed")

    module = (
        database
        if filename.endswith((".sqlite", ".duckdb"))
        else documents
        if filename.endswith((".txt", ".docx"))
        else structured
        if filename.endswith((".json", ".ics"))
        else _sheets
    )
    _swap_after_resolve(monkeypatch, module, target, outside)

    assert check()(workspace) is True


def test_image_and_pdf_page_readers_keep_original_bytes_on_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Image and PDF-render criteria read verified bytes without reopening by path."""
    import pdf2image
    from PIL import Image

    workspace = tmp_path / "workspace"
    reference = tmp_path / "tests" / "reference"
    workspace.mkdir()
    reference.mkdir(parents=True)
    img = workspace / "out.png"
    outside_img = tmp_path / "outside.png"
    ref_img = reference / "expected.png"
    _write_png(img, (0, 0, 0))
    _write_png(outside_img, (255, 255, 255))
    _write_png(ref_img, (0, 0, 0))

    _swap_after_resolve(monkeypatch, images, img, outside_img)
    assert rk.image_region_similarity("out.png", str(ref_img))(
        workspace
    ) == pytest.approx(1.0)

    pdf = workspace / "out.pdf"
    outside_pdf = tmp_path / "outside.pdf"
    pdf.write_bytes(b"%PDF-original")
    outside_pdf.write_bytes(b"%PDF-borrowed")
    seen: list[tuple[Path, bytes]] = []

    def fake_convert_from_path(pdf_path: Path, **_kwargs):
        """Capture temp copy path and bytes passed to convert_from_path."""
        seen.append((Path(pdf_path), Path(pdf_path).read_bytes()))
        return [Image.new("RGB", (1, 1), color=(0, 0, 0))]

    def fail_convert_from_bytes(*_args, **_kwargs):
        """Fail if in-memory PDF byte rasterization is called."""
        raise AssertionError("convert_from_bytes must not be called")

    monkeypatch.setattr(pdf2image, "convert_from_path", fake_convert_from_path)
    monkeypatch.setattr(pdf2image, "convert_from_bytes", fail_convert_from_bytes)
    _swap_after_resolve(monkeypatch, images, pdf, outside_pdf)

    assert rk.pdf_page_similarity("out.pdf", str(ref_img))(workspace) == pytest.approx(
        1.0
    )
    assert len(seen) == 1
    assert seen[0][0] != pdf
    assert seen[0][1] == b"%PDF-original"


@pytest.mark.parametrize(
    ("filename", "writer", "check"),
    [
        (
            "swap.json",
            lambda p, v: p.write_text(f'{{"v": "{v}"}}', encoding="utf-8"),
            lambda: rk.json_query_matches("swap.json", "$.v", expected="borrowed"),
        ),
        (
            "swap.sqlite",
            _make_sqlite,
            lambda: rk.db_query_matches(
                "swap.sqlite", "SELECT v FROM items", expected="borrowed"
            ),
        ),
        (
            "swap.xlsx",
            _make_xlsx,
            lambda: rk.sheet_cell_matches("swap.xlsx", "A1", expected="borrowed"),
        ),
    ],
)
def test_check_then_open_swap_is_refused_via_o_nofollow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    writer: Callable[[Path, str], None],
    check: Callable[[], Any],
) -> None:
    """Symlink swaps between refusal check and open fail via O_NOFOLLOW."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / f"secret_{filename}"
    workspace.mkdir()
    target = workspace / filename
    writer(target, "original")
    writer(outside, "borrowed")

    _swap_after_refusal_check(monkeypatch, target, outside)
    assert check()(workspace) is False


def _track_private_temp_dirs(
    monkeypatch: pytest.MonkeyPatch, module: Any, private_root: Path
) -> list[Path]:
    """Track private temp folders created under *private_root*."""
    import tempfile

    seen: list[Path] = []
    real_private_temp_dir = module.private_temp_dir
    private_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TMPDIR", str(private_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    @contextmanager
    def tracked():
        """Record temp directory existence inside the context."""
        with real_private_temp_dir() as temp_dir:
            seen.append(temp_dir)
            assert temp_dir.is_dir()
            yield temp_dir

    monkeypatch.setattr(module, "private_temp_dir", tracked)
    return seen


def test_xls_converts_without_writing_beside_artifact_and_cleans_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy .xls converts in a private dir outside workspace and removes it."""
    private_root = tmp_path / "cache-root"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _make_xls_html(workspace / "legacy.xls", "ok")
    seen_dirs = _track_private_temp_dirs(monkeypatch, _sheets, private_root)

    assert rk.sheet_cell_matches("legacy.xls", "A1", expected="ok")(workspace) is True
    assert len(seen_dirs) == 1
    assert seen_dirs[0].parent == private_root
    assert not seen_dirs[0].exists()
    assert list(workspace.iterdir()) == [workspace / "legacy.xls"]
    assert private_root.exists()
    assert list(private_root.iterdir()) == []


def test_parent_dir_swap_between_check_and_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swapping a parent dir to an outside folder before open is refused."""
    workspace = tmp_path / "workspace"
    sub = workspace / "sub"
    outside_dir = tmp_path / "outside_dir"
    sub.mkdir(parents=True)
    outside_dir.mkdir()
    (sub / "out.json").write_text('{"v": "original"}', encoding="utf-8")
    (outside_dir / "out.json").write_text('{"v": "borrowed"}', encoding="utf-8")

    real_refusal = _sheets.artifact_refusal

    def swap_parent(path: Path, root: Path) -> str | None:
        """Replace parent directory with symlink after refusal check."""
        reason = real_refusal(path, root)
        if sub.exists() and not sub.is_symlink():
            (sub / "out.json").unlink()
            sub.rmdir()
            sub.symlink_to(outside_dir)
        return reason

    monkeypatch.setattr(_sheets, "artifact_refusal", swap_parent)
    assert (
        rk.json_query_matches("sub/out.json", "$.v", expected="borrowed")(workspace)
        is False
    )


def test_hard_links_remain_allowed_for_artifacts(tmp_path: Path) -> None:
    """Multiple hard links on a regular workspace file stay permitted."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source.txt"
    source.write_text("hardlink-ok", encoding="utf-8")
    link = workspace / "alias.txt"
    link.hardlink_to(source)

    assert (
        rk.document_text_matches("alias.txt", expected="hardlink-ok")(workspace) is True
    )


def _swap_target_on_open(
    monkeypatch: pytest.MonkeyPatch,
    leaf_name: str,
    swap_fn: Callable[[], None],
) -> None:
    """Invoke *swap_fn* right before ``os.open`` opens *leaf_name* via ``dir_fd``."""
    import os

    from ge_criteria import _evidence

    real_open = os.open

    def hooked_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        """Run *swap_fn* at leaf open so O_NOFOLLOW or O_NONBLOCK fstat triggers."""
        if kwargs.get("dir_fd") is not None and path == leaf_name:
            swap_fn()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(_evidence.os, "open", hooked_open)


def test_eloop_on_os_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swapping target to a symlink between lstat and os.open hits O_NOFOLLOW ELOOP."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    workspace.mkdir()
    outside.write_text("secret", encoding="utf-8")
    swap_target = workspace / "race.txt"
    swap_target.write_text("clean", encoding="utf-8")

    def replace_with_symlink() -> None:
        """Replace regular target with an outside symlink."""
        if swap_target.exists() and not swap_target.is_symlink():
            swap_target.unlink()
            swap_target.symlink_to(outside)

    _swap_target_on_open(monkeypatch, "race.txt", replace_with_symlink)
    assert rk.document_text_matches("race.txt", expected="secret")(workspace) is False


def test_fifo_swap_on_os_open_is_refused_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swapping target to a FIFO between lstat and open fails via O_NONBLOCK+fstat."""
    import os

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fifo_target = workspace / "race_fifo.txt"
    fifo_target.write_text("clean", encoding="utf-8")

    def replace_with_fifo() -> None:
        """Replace regular target with a FIFO node having no writer."""
        if fifo_target.is_file():
            fifo_target.unlink()
            os.mkfifo(fifo_target)

    _swap_target_on_open(monkeypatch, "race_fifo.txt", replace_with_fifo)
    assert (
        rk.document_text_matches("race_fifo.txt", expected="clean")(workspace) is False
    )


def test_styled_xlsx_docx_table_parts_and_jsonl_keep_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Styled xlsx, docx tables/parts, and jsonl readers keep verified bytes."""
    from openpyxl.styles import Font

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    styled = workspace / "styled.xlsx"
    styled_out = tmp_path / "styled_out.xlsx"
    for p, bold in ((styled, True), (styled_out, False)):
        wb = openpyxl.Workbook()
        assert wb.active is not None
        wb.active["A1"] = "hdr"
        wb.active["A1"].font = Font(bold=bold)
        wb.save(p)
    _swap_after_resolve(monkeypatch, _sheets, styled, styled_out)
    assert rk.sheet_bold("styled.xlsx", "A1", bold=True)(workspace) is True

    doc_tbl = workspace / "table.docx"
    doc_tbl_out = tmp_path / "table_out.docx"
    for p, cell in ((doc_tbl, "orig-cell"), (doc_tbl_out, "bad-cell")):
        d = Document()
        d.add_table(1, 1).cell(0, 0).text = cell
        d.save(str(p))
    parts_doc = workspace / "parts.docx"
    parts_out = tmp_path / "parts_out.docx"
    for p, n_paras in ((parts_doc, 1), (parts_out, 3)):
        d = Document()
        for i in range(n_paras):
            d.add_paragraph(f"p{i}")
        d.save(str(p))

    with monkeypatch.context() as mp:
        _swap_after_resolve(mp, documents, doc_tbl, doc_tbl_out)
        assert (
            rk.docx_table_cell_matches("table.docx", 0, 0, expected="orig-cell")(
                workspace
            )
            is True
        )
    with monkeypatch.context() as mp:
        _swap_after_resolve(mp, documents, parts_doc, parts_out)
        assert rk.document_part_count("parts.docx", expected=1)(workspace) is True

    jsonl = workspace / "events.jsonl"
    jsonl_out = tmp_path / "events_out.jsonl"
    jsonl.write_text('{"k": "orig"}\n', encoding="utf-8")
    jsonl_out.write_text('{"k": "bad"}\n', encoding="utf-8")
    _swap_after_resolve(monkeypatch, structured, jsonl, jsonl_out)
    assert (
        rk.json_query_matches("events.jsonl", "$[0].k", expected="orig")(workspace)
        is True
    )


def test_sqlite_wal_sidecar_reads_and_refuses_symlinked_wal(tmp_path: Path) -> None:
    """SQLite uncheckpointed -wal sidecar is readable and symlinked -wal is refused."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.sqlite-wal"
    workspace.mkdir()
    outside.write_text("borrowed", encoding="utf-8")

    wal_db = workspace / "wal.sqlite"
    conn = sqlite3.connect(wal_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (v TEXT)")
    conn.execute("INSERT INTO items VALUES ('wal-ok')")
    conn.commit()
    try:
        assert (
            rk.db_query_matches("wal.sqlite", "SELECT v FROM items", expected="wal-ok")(
                workspace
            )
            is True
        )
    finally:
        conn.close()

    wal_sidecar = workspace / "wal.sqlite-wal"
    wal_sidecar.unlink(missing_ok=True)
    wal_sidecar.symlink_to(outside)
    assert (
        rk.db_query_matches("wal.sqlite", "SELECT v FROM items", expected="wal-ok")(
            workspace
        )
        is False
    )


def test_duckdb_wal_sidecar_reads_and_refuses_symlinked_wal(tmp_path: Path) -> None:
    """DuckDB uncheckpointed .wal sidecar is staged and symlinked .wal is refused."""
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.duckdb.wal"
    workspace.mkdir()
    outside.write_text("borrowed", encoding="utf-8")

    wal_db = workspace / "wal.duckdb"
    conn = duckdb.connect(str(wal_db))
    conn.execute("PRAGMA disable_checkpoint_on_shutdown")
    conn.execute("CREATE TABLE items (v VARCHAR)")
    conn.execute("INSERT INTO items VALUES ('duck-wal')")
    conn.close()
    assert (workspace / "wal.duckdb.wal").exists()
    assert (
        rk.db_query_matches("wal.duckdb", "SELECT v FROM items", expected="duck-wal")(
            workspace
        )
        is True
    )

    wal_sidecar = workspace / "wal.duckdb.wal"
    wal_sidecar.unlink()
    wal_sidecar.symlink_to(outside)
    assert (
        rk.db_query_matches("wal.duckdb", "SELECT v FROM items", expected="duck-wal")(
            workspace
        )
        is False
    )


def test_private_temp_dir_cleans_up_when_db_query_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private temp folder is removed when staged database SQL raises."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _make_sqlite(workspace / "err.sqlite", "v")
    private_root = tmp_path / "cache-err"
    seen_err_dirs = _track_private_temp_dirs(monkeypatch, database, private_root)
    with pytest.raises(sqlite3.OperationalError):
        rk.db_query_matches("err.sqlite", "SELECT * FROM missing_table", expected=1)(
            workspace
        )
    assert len(seen_err_dirs) == 1
    assert not seen_err_dirs[0].exists()
    assert private_root.exists()
    assert list(private_root.iterdir()) == []


def test_verifier_probe_refuses_post_check_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifier judge-evidence probe refuses post-check parent swaps cleanly."""
    probe_ws = tmp_path / "probe_ws"
    probe_sub = probe_ws / "sub"
    probe_outside = tmp_path / "probe_outside"
    probe_sub.mkdir(parents=True)
    probe_outside.mkdir()
    evidence = probe_sub / "note.txt"
    evidence.write_text("ok", encoding="utf-8")
    (probe_outside / "note.txt").write_text("borrowed", encoding="utf-8")
    real_validate = verifier._validate_evidence_path

    def swap_before_probe_open(path: Path, allowed_root: Path):
        """Swap parent directory with symlink after _validate_evidence_path."""
        res = real_validate(path, allowed_root)
        if probe_sub.exists() and not probe_sub.is_symlink():
            evidence.unlink()
            probe_sub.rmdir()
            probe_sub.symlink_to(probe_outside)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(verifier, "_validate_evidence_path", swap_before_probe_open)
        probe = verifier._probe_file(evidence, probe_ws)
    assert probe.state is verifier.EvidenceState.UNREADABLE
    assert "escapes" in (probe.error or "")


def test_xls_conversion_reused_across_criteria_on_same_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scoped XLS cache reuses one conversion across threads and clears on exit."""
    import asyncio

    workspace = tmp_path / "workspace"
    private_root = tmp_path / "xls-cache"
    workspace.mkdir()
    _make_xls_html(workspace / "multi.xls", "cached-ok")
    seen_dirs = _track_private_temp_dirs(monkeypatch, _sheets, private_root)

    async def run_parallel() -> list[bool]:
        """Evaluate multiple .xls criteria concurrently under one run cache."""
        crit = rk.sheet_cell_matches("multi.xls", "A1", expected="cached-ok")
        with _sheets.xls_conversion_cache():
            assert await asyncio.to_thread(crit, workspace) is True
            return list(
                await asyncio.gather(
                    *(asyncio.to_thread(crit, workspace) for _ in range(4))
                )
            )

    assert asyncio.run(run_parallel()) == [True] * 4
    assert len(seen_dirs) == 1
    # Cache releases cleanly once the run scope exits.
    assert (
        rk.sheet_cell_matches("multi.xls", "A1", expected="cached-ok")(workspace)
        is True
    )
    assert len(seen_dirs) == 2

    # Parent symlink cycles raise NotRegularFileError cleanly via seen_symlinks.
    (workspace / "loop_a").symlink_to("loop_b")
    (workspace / "loop_b").symlink_to("loop_a")
    from ge_criteria import _evidence

    with pytest.raises(_evidence.NotRegularFileError, match="loop"):
        _evidence.open_regular(workspace / "loop_a" / "x.txt", root=workspace)


def test_temp_copy_streams_without_home_and_dir_fd_blocks_mid_open_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """temp_copy streams without buffering/HOME and dir_fd blocks parent swaps."""
    import os
    import tempfile

    from ge_criteria import _evidence

    workspace = tmp_path / "ws_stream"
    sub = workspace / "sub"
    outside_dir = tmp_path / "outside_pingpong"
    private_root = tmp_path / "custom_tmp"
    sub.mkdir(parents=True)
    outside_dir.mkdir()
    private_root.mkdir()
    (sub / "data.bin").write_bytes(b"payload")
    (outside_dir / "data.bin").write_bytes(b"borrowed")

    monkeypatch.setenv("HOME", str(tmp_path / "missing_home"))
    monkeypatch.setenv("TMPDIR", str(private_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    handle = _evidence.open_regular(sub / "data.bin", root=workspace)
    with _evidence.OpenedArtifact(sub / "data.bin", handle) as artifact:
        assert not hasattr(artifact, "_cached_bytes")
        with monkeypatch.context() as mp:
            mp.setattr(
                artifact,
                "read_bytes",
                lambda: (_ for _ in ()).throw(AssertionError("should stream")),
            )
            with _evidence.private_temp_dir() as temp_dir:
                assert temp_dir.parent == private_root
                copied = artifact.temp_copy(temp_dir)
                assert copied.read_bytes() == b"payload"

    # Swap sub -> outside_dir right when _open_anchored tries to open segment "sub".
    real_open = os.open

    def ping_pong_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        """Replace directory segment with outside symlink before O_NOFOLLOW open."""
        if kwargs.get("dir_fd") is not None and path == "sub" and not sub.is_symlink():
            (sub / "data.bin").unlink()
            sub.rmdir()
            sub.symlink_to(outside_dir)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(_evidence.os, "open", ping_pong_open)
    with pytest.raises(_evidence.NotRegularFileError, match="escapes"):
        _evidence.open_regular(sub / "data.bin", root=workspace)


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


def test_parent_dotdot_resolves_after_directory_symlink(tmp_path: Path) -> None:
    """Lexical '..' walks relative to expanded directory symlinks under root."""
    workspace = tmp_path / "workspace"
    child = workspace / "nested" / "child"
    child.mkdir(parents=True)
    (workspace / "data.txt").write_text("root", encoding="utf-8")
    (workspace / "nested" / "data.txt").write_text("nested", encoding="utf-8")
    (workspace / "link").symlink_to(workspace / "nested" / "child")

    assert (
        rk.document_text_matches("link/../data.txt", expected="nested")(workspace)
        is True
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


def test_in_root_directory_symlinks_and_sqlite_hot_journal_and_root_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-root links stay allowed while hot journals and root swaps fail closed."""
    from ge_criteria import _evidence

    workspace = tmp_path / "workspace"
    real_dir = workspace / "real_dir"
    real_dir.mkdir(parents=True)
    (real_dir / "note.txt").write_text("in-root-ok", encoding="utf-8")
    (workspace / "rel_link").symlink_to("real_dir")
    (workspace / "abs_link").symlink_to(real_dir)

    assert (
        rk.document_text_matches("rel_link/note.txt", expected="in-root-ok")(workspace)
        is True
    )
    assert (
        rk.document_text_matches("abs_link/note.txt", expected="in-root-ok")(workspace)
        is True
    )
    assert (
        rk.document_text_matches(
            "rel_link/../rel_link/note.txt", expected="in-root-ok"
        )(workspace)
        is True
    )
    (workspace / "formfeed.txt").write_text("page1\fpage2", encoding="utf-8")
    assert rk.document_part_count("formfeed.txt", expected=2)(workspace) is True

    # SQLite hot rollback journal or symlinked -journal must be refused.
    db_path = workspace / "roll.sqlite"
    _make_sqlite(db_path, "committed")
    outside_jr = tmp_path / "outside.journal"
    outside_jr.write_bytes(b"\x00" * 16)
    journal_path = workspace / "roll.sqlite-journal"
    journal_path.symlink_to(outside_jr)
    assert (
        rk.db_query_matches("roll.sqlite", "SELECT v FROM items", expected="committed")(
            workspace
        )
        is False
    )
    journal_path.unlink()
    journal_path.write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x00" * 16)
    with pytest.raises(database.DatabaseError, match="rollback journal"):
        rk.db_query_matches("roll.sqlite", "SELECT v FROM items", expected="committed")(
            workspace
        )

    # Staged DuckDB files preserve basename so catalog-qualified SQL still works.
    _make_duckdb(workspace / "warehouse.duckdb", "cat-ok")
    assert (
        rk.db_query_matches(
            "warehouse.duckdb", "SELECT v FROM warehouse.main.items", expected="cat-ok"
        )(workspace)
        is True
    )

    # Mismatched root dir_fd inode vs resolved_root must raise NotRegularFileError.
    outside_root = tmp_path / "outside_root"
    outside_root.mkdir()
    real_os_stat = _evidence.os.stat

    def shifted_root_stat(p: Any, *args: Any, **kwargs: Any):
        """Return outside_root stat when checking resolved_root after opening."""
        if Path(p) == workspace.resolve() and kwargs.get("follow_symlinks") is False:
            return real_os_stat(outside_root, *args, **kwargs)
        return real_os_stat(p, *args, **kwargs)

    monkeypatch.setattr(_evidence.os, "stat", shifted_root_stat)
    with pytest.raises(_evidence.NotRegularFileError, match="escapes"):
        _evidence.open_regular(real_dir / "note.txt", root=workspace)


def test_absolute_symlink_target_preserves_dotdot_and_wal_mid_copy_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absolute link targets preserve '..' and WAL mid-copy mutation retries cleanly."""
    workspace = tmp_path / "workspace"
    nested_sub = workspace / "nested" / "sub"
    nested_sub.mkdir(parents=True)
    (workspace / "target.txt").write_text("root-wrong", encoding="utf-8")
    (workspace / "nested" / "target.txt").write_text("nested-ok", encoding="utf-8")
    (workspace / "inner_link").symlink_to(nested_sub)
    (workspace / "abs_nested").symlink_to(workspace / "inner_link" / "..")

    assert (
        rk.document_text_matches("abs_nested/target.txt", expected="nested-ok")(
            workspace
        )
        is True
    )

    # Simulate a WAL sidecar changing stat_key during its first copy attempt.
    wal_db = workspace / "wal_retry.sqlite"
    conn = sqlite3.connect(wal_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (v TEXT)")
    conn.execute("INSERT INTO items VALUES ('wal-retried')")
    conn.commit()
    try:
        real_stat_key = database.OpenedArtifact.stat_key
        wal_calls = 0

        def shift_wal_once(self: Any) -> tuple[int, int, int, int, int]:
            """Alter -wal stat key once right after temp_copy finishes."""
            nonlocal wal_calls
            key = real_stat_key(self)
            if self.name.endswith("-wal"):
                wal_calls += 1
                if wal_calls == 3:
                    return (key[0], key[1], key[2] + 1, key[3], key[4])
            return key

        monkeypatch.setattr(database.OpenedArtifact, "stat_key", shift_wal_once)
        query = rk.db_query_matches(
            "wal_retry.sqlite", "SELECT v FROM items", expected="wal-retried"
        )
        assert query(workspace) is True
        assert wal_calls >= 6
    finally:
        conn.close()
