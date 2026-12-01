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
    wb = openpyxl.Workbook()
    assert wb.active is not None
    wb.active["A1"] = value
    wb.save(path)


def _make_xls_html(path: Path, value: str) -> None:
    path.write_text(f"<table><tr><td>{value}</td></tr></table>", encoding="utf-8")


def _make_docx(path: Path, text: str) -> None:
    doc = Document()
    doc.add_paragraph(text)
    doc.save(str(path))


def _make_sqlite(path: Path, value: str) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE items (v TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (value,))


def _make_duckdb(path: Path, value: str) -> None:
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
    seen: list[bytes] = []

    def fake_convert_from_bytes(data: bytes, **_kwargs):
        """Capture PDF bytes passed to convert_from_bytes."""
        seen.append(data)
        return [Image.new("RGB", (1, 1), color=(0, 0, 0))]

    def fail_convert_from_path(*_args, **_kwargs):
        """Fail if path-based PDF rasterization is called."""
        raise AssertionError("convert_from_path must not be called")

    monkeypatch.setattr(pdf2image, "convert_from_bytes", fake_convert_from_bytes)
    monkeypatch.setattr(pdf2image, "convert_from_path", fail_convert_from_path)
    _swap_after_resolve(monkeypatch, images, pdf, outside_pdf)

    assert rk.pdf_page_similarity("out.pdf", str(ref_img))(workspace) == pytest.approx(
        1.0
    )
    assert seen == [b"%PDF-original"]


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
    seen: list[Path] = []
    real_private_temp_dir = module.private_temp_dir

    @contextmanager
    def tracked():
        """Record temp directory existence inside the context."""
        with real_private_temp_dir() as temp_dir:
            seen.append(temp_dir)
            assert temp_dir.is_dir()
            yield temp_dir

    monkeypatch.setattr("ge_criteria._evidence._PRIVATE_TMP_ROOT", private_root)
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


def test_eloop_on_os_open_and_styled_docx_jsonl_and_wal_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise O_NOFOLLOW ELOOP, styled/table/jsonl readers, WALs, and cleanup."""
    import os

    from openpyxl.styles import Font

    from ge_criteria import _evidence

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.txt"
    workspace.mkdir()
    outside.write_text("secret", encoding="utf-8")

    # Swap after path.lstat() inside open_regular so os.open(O_NOFOLLOW) hits ELOOP.
    real_open = os.open
    swap_target = workspace / "race.txt"
    swap_target.write_text("clean", encoding="utf-8")

    def open_with_eloop_race(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        """Swap target for symlink right before os.open."""
        if (
            Path(path) == swap_target
            and swap_target.exists()
            and not swap_target.is_symlink()
        ):
            swap_target.unlink()
            swap_target.symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(_evidence.os, "open", open_with_eloop_race)
        assert (
            rk.document_text_matches("race.txt", expected="secret")(workspace) is False
        )

    # Styled xlsx + docx table + doc part count + jsonl readers under post-resolve swap.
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

    # SQLite uncheckpointed WAL sidecar is readable, and a symlinked -wal is refused.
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

    # Private temp dir cleans up even when SQL raises.
    wal_sidecar.unlink(missing_ok=True)
    private_root = tmp_path / "cache-err"
    seen_err_dirs = _track_private_temp_dirs(monkeypatch, database, private_root)
    with pytest.raises(sqlite3.OperationalError):
        rk.db_query_matches("wal.sqlite", "SELECT * FROM missing_table", expected=1)(
            workspace
        )
    assert len(seen_err_dirs) == 1
    assert not seen_err_dirs[0].exists()
    assert private_root.exists()
    assert list(private_root.iterdir()) == []

    # Verifier judge-evidence probe refuses post-check parent swaps via open_regular.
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
