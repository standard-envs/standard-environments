"""Spreadsheet criteria -- coverage for all 14 legacy check types.

Ten value operators plus four formatting properties, exercised against real
.xlsx and .csv fixtures rather than mocks, because every bug worth catching
here lives in openpyxl's data model.

Criteria are invoked the way a task's tests/ file invokes them -- through
``rk`` -- so these tests cover registration and argument binding too.
"""

from __future__ import annotations

import pytest
import rewardkit as rk

import ge_criteria  # noqa: F401 -- registers the criteria
from ge_criteria._compare import CheckError
from ge_criteria._sheets import SheetError

# --- the ten value check types ----------------------------------------------


@pytest.mark.parametrize(
    "cell,op,kwargs,expected",
    [
        ("A2", "exact_match", {"expected": "North"}, True),
        ("A2", "exact_match", {"expected": "north"}, True),  # case-insensitive default
        ("A2", "exact_match", {"expected": "north", "case_sensitive": True}, False),
        ("A2", "contains", {"expected": "ort"}, True),
        ("A2", "not_contains", {"expected": "South"}, True),
        ("A2", "regex", {"expected": r"^N\w+$"}, True),
        ("B2", "equals_number", {"expected": 1200.50}, True),
        ("B2", "equals_number", {"expected": 999}, False),
        ("B2", "greater_than", {"minimum": 1000}, True),
        ("B2", "less_than", {"maximum": 1000}, False),
        ("B2", "between", {"minimum": 1000, "maximum": 1500}, True),
        ("A2", "not_empty", {}, True),
        ("Z99", "is_empty", {}, True),
    ],
)
def test_value_operators_on_xlsx(workspace, cell, op, kwargs, expected):
    check = rk.sheet_cell_matches("book.xlsx", cell, op=op, **kwargs)
    assert check(workspace) is expected


@pytest.mark.parametrize(
    "cell,op,kwargs,expected",
    [
        ("A2", "exact_match", {"expected": "North"}, True),
        ("B3", "equals_number", {"expected": 980}, True),  # "$980" coerces
        ("B5", "equals_number", {"expected": 2100}, True),  # "2,100.00" coerces
        ("C5", "equals_number", {"expected": 0.12}, True),  # "12%" coerces
        ("D4", "is_empty", {}, True),
    ],
)
def test_value_operators_on_csv(workspace, cell, op, kwargs, expected):
    """CSV goes through the same operators, including currency coercion."""
    check = rk.sheet_cell_matches("sales.csv", cell, op=op, **kwargs)
    assert check(workspace) is expected


# --- ranges and partial credit ----------------------------------------------


def test_range_all_mode_requires_every_cell(workspace):
    assert (
        rk.sheet_cell_matches("book.xlsx", "B2:B4", op="not_empty")(workspace) is True
    )
    assert (
        rk.sheet_cell_matches("book.xlsx", "B2:B4", op="greater_than", minimum=1000)(
            workspace
        )
        is False  # B3 is 980
    )


def test_range_ratio_mode_gives_partial_credit(workspace):
    score = rk.sheet_cell_matches(
        "book.xlsx", "B2:B4", op="greater_than", minimum=1000, mode="ratio"
    )(workspace)
    assert score == pytest.approx(2 / 3)


def test_range_any_mode(workspace):
    assert (
        rk.sheet_cell_matches(
            "book.xlsx", "B2:B4", op="less_than", maximum=1000, mode="any"
        )(workspace)
        is True
    )


def test_reversed_range_normalises(workspace):
    assert (
        rk.sheet_cell_matches("book.xlsx", "B4:B2", op="not_empty")(workspace) is True
    )


# --- the four formatting check types ----------------------------------------


def test_fill_color(workspace):
    assert rk.sheet_fill_color("book.xlsx", "A1", color="4472C4")(workspace) is True
    assert rk.sheet_fill_color("book.xlsx", "A1", color="#4472C4")(workspace) is True
    assert rk.sheet_fill_color("book.xlsx", "A1", color="FF0000")(workspace) is False
    assert rk.sheet_fill_color("book.xlsx", "A2", color="4472C4")(workspace) is False


def test_font_color(workspace):
    assert rk.sheet_font_color("book.xlsx", "A1", color="FFFFFF")(workspace) is True
    assert rk.sheet_font_color("book.xlsx", "A1", color="000000")(workspace) is False


def test_bold(workspace):
    assert rk.sheet_bold("book.xlsx", "A1:C1", bold=True)(workspace) is True
    assert rk.sheet_bold("book.xlsx", "A2", bold=False)(workspace) is True
    assert rk.sheet_bold("book.xlsx", "A2", bold=True)(workspace) is False


def test_formula_equals_normalises_case_and_whitespace(workspace):
    assert (
        rk.sheet_formula_equals("book.xlsx", "B5", formula="=SUM(B2:B4)")(workspace)
        is True
    )
    assert (
        rk.sheet_formula_equals("book.xlsx", "B5", formula="sum( B2:B4 )")(workspace)
        is True
    )
    assert (
        rk.sheet_formula_equals("book.xlsx", "B5", formula="=AVERAGE(B2:B4)")(workspace)
        is False
    )


def test_formula_check_on_a_value_cell_fails(workspace):
    assert (
        rk.sheet_formula_equals("book.xlsx", "B2", formula="=SUM(B2:B4)")(workspace)
        is False
    )


def test_formatting_ratio_mode(workspace):
    score = rk.sheet_bold("book.xlsx", "A1:A3", bold=True, mode="ratio")(workspace)
    assert score == pytest.approx(1 / 3)  # only the header row is bold


# --- sheet selection and structure ------------------------------------------


def test_sheet_argument_selects_the_worksheet(workspace):
    assert (
        rk.sheet_cell_matches(
            "book.xlsx", "A1", expected="detail sheet", sheet="Detail"
        )(workspace)
        is True
    )


def test_default_sheet_is_the_first_by_position(workspace):
    assert (
        rk.sheet_cell_matches("book.xlsx", "A1", expected="Region")(workspace) is True
    )


def test_sheet_exists(workspace):
    assert rk.sheet_exists("book.xlsx", sheet="Detail")(workspace) is True
    assert rk.sheet_exists("book.xlsx", sheet="Nope")(workspace) is False


def test_row_count(workspace):
    assert rk.sheet_row_count("book.xlsx", expected=5)(workspace) is True
    assert (
        rk.sheet_row_count("book.xlsx", expected=3, op="greater_than")(workspace)
        is True
    )


def test_formula_cell_reads_as_its_cached_value(workspace):
    """data_only=True means B5 yields the computed sum, not '=SUM(...)'.

    openpyxl has no calculation engine, so a workbook written by openpyxl has
    no cached value. This documents the real behaviour rather than pretending
    otherwise: grade formula text with sheet_formula_equals.
    """
    assert rk.sheet_cell_matches("book.xlsx", "B5", op="is_empty")(workspace) is True


# --- artifact selection ------------------------------------------------------


def test_glob_resolves_an_unknown_filename(workspace):
    assert (
        rk.sheet_cell_matches(
            "report_*.csv", "A2", op="equals_number", expected=5780.50
        )(workspace)
        is True
    )


def test_missing_file_scores_zero_rather_than_raising(workspace):
    """See tests/test_missing_artifact.py -- the nop gate depends on this."""
    assert rk.sheet_cell_matches("absent.xlsx", "A1")(workspace) is False


# --- authoring errors surface as errors -------------------------------------


def test_sheet_qualified_reference_is_rejected(workspace):
    with pytest.raises(SheetError, match="sheet-qualified reference"):
        rk.sheet_cell_matches("book.xlsx", "Detail!A1")(workspace)


def test_missing_sheet_raises_rather_than_scoring_zero(workspace):
    with pytest.raises(SheetError, match="not found"):
        rk.sheet_cell_matches("book.xlsx", "A1", sheet="Ghost")(workspace)


def test_bad_cell_reference_raises(workspace):
    with pytest.raises(SheetError, match="invalid cell reference"):
        rk.sheet_cell_matches("book.xlsx", "1A")(workspace)


def test_unknown_operator_raises(workspace):
    with pytest.raises(CheckError, match="unknown operator"):
        rk.sheet_cell_matches("book.xlsx", "A2", op="sorta_equals")(workspace)


def test_unknown_mode_raises(workspace):
    with pytest.raises(SheetError, match="unknown mode"):
        rk.sheet_cell_matches("book.xlsx", "A2:A3", op="not_empty", mode="most")(
            workspace
        )


def test_formatting_check_on_csv_raises(workspace):
    with pytest.raises(SheetError, match="require an Excel file"):
        rk.sheet_bold("sales.csv", "A1")(workspace)


def test_html_xls_stages_verified_companion_files(tmp_path):
    """Frame-backed HTML .xls stages one-level verified companion files safely."""
    ws = tmp_path / "workspace"
    comp = ws / "report_files"
    comp.mkdir(parents=True)
    (ws / "report.xls").write_text(
        '<html><frameset><frame src="report_files/tabstrip.htm" name="frTabs">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )
    (comp / "tabstrip.htm").write_text(
        "<html><body><table><tr>"
        '<td><a href="sheet001.htm">Summary</a></td>'
        '<td><a href="sheet002.htm">Details</a></td>'
        "</tr></table></body></html>",
        encoding="utf-8",
    )
    (comp / "sheet001.htm").write_text("<table><tr><td>s1</td></tr></table>")
    (comp / "sheet002.htm").write_text("<table><tr><td>sheet2-ok</td></tr></table>")

    assert (
        rk.sheet_cell_matches(
            "report.xls", "A1", sheet="Details", expected="sheet2-ok"
        )(ws)
        is True
    )


def test_html_xls_refuses_symlinked_and_non_regular_companion_entries(tmp_path):
    """Symlinked companion folders/files and subdirectories are refused."""
    from ge_criteria._sheets import RefusedArtifact, load_grid

    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (outside / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (outside / "sheet001.htm").write_text("<table><tr><td>leaked</td></tr></table>")
    xls = ws / "report.xls"
    xls.write_text(
        '<html><frameset><frame src="report_files/tabstrip.htm" name="frTabs">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )

    comp = ws / "report_files"
    comp.symlink_to(outside)
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls")
    comp.unlink()

    comp.mkdir()
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (comp / "sheet001.htm").symlink_to(outside / "sheet001.htm")
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls")
    (comp / "sheet001.htm").unlink()

    (comp / "sheet001.htm").write_text("<table><tr><td>ok</td></tr></table>")
    nested = comp / "nested"
    nested.mkdir()
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="nested/sheet002.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (nested / "sheet002.htm").write_text("<table><tr><td>deep-ok</td></tr></table>")
    assert rk.sheet_cell_matches(
        "report.xls", "A1", expected="deep-ok", sheet="Details"
    )(ws)

    (nested / "evil.htm").symlink_to(outside / "sheet001.htm")
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls", sheet="Details")


def test_xls_cache_skips_temp_dir_when_no_xls_runs(tmp_path, monkeypatch):
    """Non-XLS verifier runs never allocate the XLS cache temp directory."""
    import asyncio

    from rewardkit import Reward

    from ge_criteria import _sheets, verifier

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "data.csv").write_text("col\nok\n", encoding="utf-8")

    def forbid_temp_dir():
        """Fail if XLS cache tries to allocate a temp folder eagerly."""
        raise PermissionError("temp dir should not be created without .xls")

    monkeypatch.setattr(_sheets, "private_temp_dir", forbid_temp_dir)

    def check_csv() -> bool:
        """Check cell A2 of a workspace CSV artifact."""
        return rk.sheet_cell_matches("data.csv", "A2", expected="ok")(ws)

    check_csv._criterion_name = "csv-cell"
    executions = asyncio.run(
        verifier._run_all_resilient(
            [Reward(criteria=[check_csv], name="csv-only")],
            max_concurrent_programmatic=1,
            max_concurrent_llm=1,
            max_concurrent_agent=1,
            judge_attempt_timeout=None,
            on_progress=lambda _done, _pending: None,
        )
    )
    assert len(executions) == 1
    assert executions[0].error is None
    assert [s.value for s in executions[0].reward.scores] == [1.0]


def test_xls_cache_is_lock_free_and_skips_stale_conversion(tmp_path, monkeypatch):
    """Cache avoids threading locks and does not store shifted conversions."""
    from ge_criteria import _sheets

    assert not hasattr(_sheets, "threading")
    ws = tmp_path / "workspace"
    ws.mkdir()
    xls = ws / "book.xls"
    xls.write_text("<table><tr><td>v1</td></tr></table>", encoding="utf-8")

    real_convert = _sheets._convert_xls_to
    real_stat_key = _sheets.OpenedArtifact.stat_key
    shifted = False
    convert_calls = 0

    def shift_during_convert(artifact, temp_dir, destination, *, workspace=None):
        """Modify stat_key after first conversion completes so cache skip triggers."""
        nonlocal shifted, convert_calls
        convert_calls += 1
        out = real_convert(artifact, temp_dir, destination, workspace=workspace)
        if convert_calls == 1:
            shifted = True
        return out

    monkeypatch.setattr(_sheets, "_convert_xls_to", shift_during_convert)
    real_stat = real_stat_key

    def fake_shifted_key(self):
        """Return shifted stat_key once after convert #1, keeping key1 for call #2."""
        nonlocal shifted
        key = real_stat(self)
        if shifted:
            shifted = False
            return (key[0], key[1], key[2], key[3] + 1, key[4])
        return key

    monkeypatch.setattr(_sheets.OpenedArtifact, "stat_key", fake_shifted_key)
    with _sheets.xls_conversion_cache():
        assert rk.sheet_cell_matches("book.xls", "A1", expected="v1")(ws) is True
        # Because stat_key shifted during convert #1, state.entries remains empty:
        state = _sheets._XLS_CACHE.get()
        assert state is not None
        assert state.entries == {}
        # With the same key1 on lookup #2, an unguarded store would wrongly cache-hit:
        assert rk.sheet_cell_matches("book.xls", "A1", expected="v1")(ws) is True
        assert convert_calls == 2
        # Stable conversion #2 IS cached cleanly on repeat read:
        assert rk.sheet_cell_matches("book.xls", "A1", expected="v1")(ws) is True
        assert convert_calls == 2


def test_csv_cp1252_fallback_rewinds_stream_between_decode_attempts(
    tmp_path, monkeypatch
):
    """Non-UTF-8 CSV rewinds stream cleanly before falling back to cp1252."""
    from ge_criteria import _sheets

    ws = tmp_path / "workspace"
    ws.mkdir()
    # 0x93/0x94 are smart quotes only in cp1252 (not UTF-8 or latin-1 C1).
    (ws / "legacy.csv").write_bytes(b"note\n\x93smart\x94\n")

    start_offsets = []
    real_stream = _sheets.OpenedArtifact.stream

    def spy_stream(self):
        """Record stream offset after rewind for each decode attempt."""
        borrowed = real_stream(self)
        start_offsets.append(borrowed.tell())
        return borrowed

    monkeypatch.setattr(_sheets.OpenedArtifact, "stream", spy_stream)
    assert rk.sheet_cell_matches("legacy.csv", "A2", expected="“smart”")(ws) is True
    assert start_offsets == [0, 0, 0]


def test_xlsx_stream_propagates_caller_file_not_found_on_cache_hit(
    tmp_path, monkeypatch
):
    """Caller FileNotFoundError inside cached _xlsx_stream must propagate directly."""
    from ge_criteria import _sheets
    from ge_criteria._evidence import open_regular

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "book.xls").write_text(
        "<table><tr><td>ok</td></tr></table>", encoding="utf-8"
    )

    convert_calls = 0
    real_convert = _sheets._convert_xls_to

    def counted_convert(*args, **kwargs):
        """Count conversions so second _xlsx_stream confirms a cache hit."""
        nonlocal convert_calls
        convert_calls += 1
        return real_convert(*args, **kwargs)

    monkeypatch.setattr(_sheets, "_convert_xls_to", counted_convert)

    with (
        _sheets.xls_conversion_cache(),
        open_regular(ws / "book.xls", root=ws) as handle,
    ):
        artifact = _sheets.OpenedArtifact(ws / "book.xls", handle)
        with _sheets._xlsx_stream(artifact, ws) as first_stream:
            assert first_stream.read(2) == b"PK"
        assert convert_calls == 1
        with (
            pytest.raises(FileNotFoundError, match="caller missing path"),
            _sheets._xlsx_stream(artifact, ws),
        ):
            raise FileNotFoundError("caller missing path")
        assert convert_calls == 1


def test_xls_cache_tracks_companion_changes_and_hardlinked_stems(tmp_path):
    """Cache invalidates on companion edits and isolates hard-linked stems."""
    import os

    from ge_criteria import _sheets
    from ge_criteria._sheets import RefusedArtifact, load_grid

    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (outside / "secret.htm").write_text("<table><tr><td>bad</td></tr></table>")

    a_xls = ws / "a.xls"
    a_xls.write_text(
        '<html><frameset><frame src="a_files/tabstrip.htm" name="frTabs">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )
    a_comp = ws / "a_files"
    a_comp.mkdir()
    (a_comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (a_comp / "sheet001.htm").write_text(
        "<table><tr><td>v1</td></tr></table>", encoding="utf-8"
    )

    b_xls = ws / "b.xls"
    os.link(a_xls, b_xls)
    b_comp = ws / "b_files"
    b_comp.mkdir()
    (b_comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (b_comp / "sheet001.htm").symlink_to(outside / "secret.htm")

    with _sheets.xls_conversion_cache():
        assert rk.sheet_cell_matches("a.xls", "A1", expected="v1", sheet="Details")(ws)
        # Hard-linked b.xls must not reuse a.xls cache entry across distinct stems.
        with pytest.raises(RefusedArtifact):
            load_grid(ws, "b.xls", sheet="Details")
        # Mutating a_files/sheet001.htm must miss stale cache and reflect v2.
        (a_comp / "sheet001.htm").write_text(
            "<table><tr><td>v2</td></tr></table>", encoding="utf-8"
        )
        assert rk.sheet_cell_matches("a.xls", "A1", expected="v2", sheet="Details")(ws)


def test_stage_xls_companions_raises_when_companion_vanishes_mid_copy(
    tmp_path, monkeypatch
):
    """Concurrent removal of a companion file raises rather than partial staging."""
    from ge_criteria import _sheets

    ws = tmp_path / "workspace"
    temp_dir = tmp_path / "temp"
    ws.mkdir()
    temp_dir.mkdir()
    xls = ws / "report.xls"
    xls.write_text("<table></table>", encoding="utf-8")
    comp = ws / "report_files"
    comp.mkdir()
    (comp / "sheet001.htm").write_text("<table><tr><td>1</td></tr></table>")
    vanishing = comp / "sheet002.htm"
    vanishing.write_text("<table><tr><td>2</td></tr></table>")

    real_open_regular_at = _sheets.open_regular_at

    def unlink_second_before_open(dir_fd, name, dir_resolved):
        """Remove sheet002.htm right before opening it to expose broad catches."""
        if name == "sheet002.htm" and vanishing.exists():
            vanishing.unlink()
        return real_open_regular_at(dir_fd, name, dir_resolved)

    monkeypatch.setattr(_sheets, "open_regular_at", unlink_second_before_open)
    with pytest.raises(FileNotFoundError):
        _sheets._stage_xls_companions(ws, xls, temp_dir)


def test_workspace_swap_after_xls_open_uses_pinned_root_for_companions(
    tmp_path, monkeypatch
):
    """Swapping workspace after workbook open cannot redirect companion reads."""
    from ge_criteria import _sheets
    from ge_criteria._sheets import load_grid

    ws = tmp_path / "ws_pin"
    ws_moved = tmp_path / "ws_pin_moved"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()

    html_xls = (
        '<html><frameset><frame src="report_files/tabstrip.htm" name="frTabs">'
        "</frameset><table></table></html>"
    )
    (ws / "report.xls").write_text(html_xls, encoding="utf-8")
    ws_comp = ws / "report_files"
    ws_comp.mkdir()
    (ws_comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (ws_comp / "sheet001.htm").write_text(
        "<table><tr><td>pinned-ok</td></tr></table>", encoding="utf-8"
    )

    out_comp = outside / "report_files"
    out_comp.mkdir()
    (out_comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (out_comp / "sheet001.htm").write_text(
        "<table><tr><td>hijacked</td></tr></table>", encoding="utf-8"
    )

    real_open = _sheets.open_verified_artifact

    def swap_workspace_after_open(workspace, target, label):
        """Replace workspace with an outside symlink right after opening workbook."""
        opened = real_open(workspace, target, label)
        if ws.exists() and not ws.is_symlink():
            ws.rename(ws_moved)
            ws.symlink_to(outside)
        return opened

    monkeypatch.setattr(_sheets, "open_verified_artifact", swap_workspace_after_open)
    grid = load_grid(ws, "report.xls", sheet="Details")
    assert grid.rows[0][0] == "pinned-ok"


def test_xls_conversion_reused_across_criteria_on_same_descriptor(
    tmp_path, monkeypatch
):
    """Lock-free XLS cache publishes atomically and reuses warm slots cleanly."""
    import asyncio
    import contextlib
    import tempfile
    import threading

    from rewardkit import Reward

    from ge_criteria import _sheets, verifier

    workspace = tmp_path / "workspace"
    private_root = tmp_path / "xls-cache"
    workspace.mkdir()
    private_root.mkdir()
    (workspace / "multi.xls").write_text(
        "<table><tr><td>cached-ok</td></tr></table>", encoding="utf-8"
    )

    seen_dirs = []
    real_private_temp_dir = _sheets.private_temp_dir
    monkeypatch.setenv("TMPDIR", str(private_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    @contextlib.contextmanager
    def tracked_temp():
        """Record created cache temp directories under private_root."""
        with real_private_temp_dir() as temp_dir:
            seen_dirs.append(temp_dir)
            assert temp_dir.is_dir()
            yield temp_dir

    monkeypatch.setattr(_sheets, "private_temp_dir", tracked_temp)

    convert_calls = 0
    convert_lock = threading.Lock()
    real_convert = _sheets._convert_xls_to

    def counted_convert(*args, **kwargs):
        """Count xls2xlsx conversions across cold race and warm hits."""
        nonlocal convert_calls
        with convert_lock:
            convert_calls += 1
        return real_convert(*args, **kwargs)

    monkeypatch.setattr(_sheets, "_convert_xls_to", counted_convert)

    def check_xls() -> bool:
        """Check cell A1 against the shared workspace .xls fixture."""
        return rk.sheet_cell_matches("multi.xls", "A1", expected="cached-ok")(workspace)

    check_xls._criterion_name = "xls-cell"
    rewards = [Reward(criteria=[check_xls], name=f"xls-{idx}") for idx in range(4)]

    executions = asyncio.run(
        verifier._run_all_resilient(
            rewards,
            max_concurrent_programmatic=4,
            max_concurrent_llm=1,
            max_concurrent_agent=1,
            judge_attempt_timeout=None,
            on_progress=lambda _done, _pending: None,
        )
    )
    assert len(executions) == 4
    assert all(exe.error is None for exe in executions)
    assert all(
        [score.value for score in exe.reward.scores] == [1.0] for exe in executions
    )
    assert 1 <= convert_calls <= 4
    assert 1 <= len(seen_dirs) <= 4
    assert all(not d.exists() for d in seen_dirs)
    # Warm reads in the same run scope reuse the cached slot without reconverting.
    before_warm = convert_calls
    with _sheets.xls_conversion_cache():
        assert check_xls() is True
        warm_calls = convert_calls
        assert check_xls() is True
        assert convert_calls == warm_calls
    assert convert_calls == before_warm + 1
    assert not seen_dirs[-1].exists()
    # Cache releases cleanly once the run scope exits.
    assert check_xls() is True
    assert convert_calls == warm_calls + 1


def test_nested_companion_open_does_not_rewalk_swapped_parent(tmp_path, monkeypatch):
    """Nested companion staging opens child dirs via cur_fd without re-walking."""
    import contextlib

    from ge_criteria import _sheets
    from ge_criteria._sheets import load_grid

    ws = tmp_path / "workspace"
    ws_moved_comp = tmp_path / "moved_comp"
    outside_comp = tmp_path / "outside_comp"
    ws.mkdir()

    (ws / "report.xls").write_text(
        '<html><frameset><frame src="report_files/tabstrip.htm" name="frTabs">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )
    comp = ws / "report_files"
    (comp / "nested").mkdir(parents=True)
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="nested/sheet002.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (comp / "nested" / "sheet002.htm").write_text(
        "<table><tr><td>pinned-nested</td></tr></table>", encoding="utf-8"
    )

    (outside_comp / "nested").mkdir(parents=True)
    (outside_comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="nested/sheet002.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (outside_comp / "nested" / "sheet002.htm").write_text(
        "<table><tr><td>swapped-nested</td></tr></table>", encoding="utf-8"
    )

    real_open_dir = _sheets.open_directory

    @contextlib.contextmanager
    def swap_report_files_after_pin(path, **kwargs):
        """Swap ws/report_files for an outside symlink once report_files is pinned."""
        with real_open_dir(path, **kwargs) as opened:
            if path == comp and comp.exists() and not comp.is_symlink():
                comp.rename(ws_moved_comp)
                comp.symlink_to(outside_comp)
            yield opened

    monkeypatch.setattr(_sheets, "open_directory", swap_report_files_after_pin)
    grid = load_grid(ws, "report.xls", sheet="Details")
    assert grid.rows[0][0] == "pinned-nested"


def test_html_xls_refuses_mht_companion_traversal_and_ssrf_urls(tmp_path, monkeypatch):
    """Companion validation refuses MHT uploads/escapes and external SSRF URLs."""
    import urllib.request

    import requests

    from ge_criteria._sheets import RefusedArtifact, load_grid

    def forbid_requests(*args, **kwargs):
        """Fail if xls2xlsx ever attempts an outbound HTTP request."""
        raise AssertionError(f"unexpected HTTP fetch: {args} {kwargs}")

    monkeypatch.setattr(requests, "get", forbid_requests)
    monkeypatch.setattr(urllib.request, "urlopen", forbid_requests)

    ws = tmp_path / "workspace"
    ws.mkdir()
    comp = ws / "report_files"
    comp.mkdir()
    (ws / "report.xls").write_text(
        '<html><frameset><frame src="report_files/tabstrip.htm" name="frTabs">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (comp / "sheet001.htm").write_text(
        '<table><tr><td><img src="http://127.0.0.1:9/probe.png">hi</td></tr></table>',
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls", sheet="Details")

    (comp / "sheet001.htm").write_text(
        '<style>@import url("http://127.0.0.1:9/x.css");</style>'
        "<table><tr><td>hi</td></tr></table>",
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls", sheet="Details")

    (comp / "styles.css").write_text(
        '@import "http://127.0.0.1:9/evil.css";', encoding="utf-8"
    )
    (comp / "sheet001.htm").write_text(
        '<link rel="stylesheet" href="styles.css"><table><tr><td>hi</td></tr></table>',
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls", sheet="Details")
    (comp / "styles.css").unlink()

    (comp / "sheet001.htm").write_text(
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        "--B\r\n"
        "Content-Location: ../../../escaped.txt\r\n\r\n"
        "pwn\r\n--B--\r\n",
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "report.xls", sheet="Details")

    (ws / "abs_mht.xls").write_text(
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        "--B\r\n"
        "Content-Location: file:///etc/passwd\r\n\r\n"
        "pwn\r\n--B--\r\n",
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "abs_mht.xls")

    (ws / "ext_mht.xls").write_text(
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        "--B\r\n"
        "Content-Location: http://169.254.169.254/evil.htm\r\n\r\n"
        "pwn\r\n--B--\r\n",
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "ext_mht.xls")

    (ws / "mht_tab_ssrf.xls").write_text(
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        "--B\r\n"
        "Content-Type: text/html\r\n"
        "Content-Location: file:///C:/book/main.htm\r\n\r\n"
        '<html><frameset><frame src="tabstrip.htm"></frameset></html>\r\n'
        "--B\r\n"
        "Content-Type: text/html\r\n"
        "Content-Location: file:///C:/book/tabstrip.htm\r\n\r\n"
        '<table><tr><td><a href="http://169.254.169.254/secret.htm">S1</a>'
        "</td></tr></table>\r\n"
        "--B--\r\n",
        encoding="utf-8",
    )
    with pytest.raises(RefusedArtifact):
        load_grid(ws, "mht_tab_ssrf.xls")


def test_iter_companion_entries_closes_sub_fd_on_listdir_error(tmp_path, monkeypatch):
    """Failing os.listdir on a newly entered subdir closes its directory fd."""
    import os

    from ge_criteria import _sheets
    from ge_criteria._evidence import open_directory, open_root_dir

    comp = tmp_path / "report_files"
    sub = comp / "nested"
    sub.mkdir(parents=True)
    events = []
    real_open_sub = _sheets.open_subdirectory_at
    real_listdir = os.listdir

    def tracked_open_sub(dir_fd, name, resolved_parent):
        """Track explicit __enter__/__exit__ calls on nested directory contexts."""
        inner = real_open_sub(dir_fd, name, resolved_parent)

        class _TrackedCtx:
            """Context wrapper recording explicit __exit__ invocations."""

            def __enter__(self):
                """Enter wrapped context and record open event."""
                val = inner.__enter__()
                events.append(("enter", name))
                return val

            def __exit__(self, exc_type, exc_val, exc_tb):
                """Exit wrapped context and record deterministic __exit__ event."""
                events.append(("exit", name))
                return inner.__exit__(exc_type, exc_val, exc_tb)

        return _TrackedCtx()

    def fail_nested_listdir(fd):
        """Raise PermissionError on the nested subdir fd to expose leaks."""
        if events and events[-1] == ("enter", "nested"):
            raise PermissionError("unreadable subdir")
        return real_listdir(fd)

    monkeypatch.setattr(_sheets, "open_subdirectory_at", tracked_open_sub)
    monkeypatch.setattr(_sheets.os, "listdir", fail_nested_listdir)

    with (
        open_root_dir(tmp_path) as (resolved_root, root_fd),
        open_directory(
            comp, root=tmp_path, root_fd=root_fd, resolved_root=resolved_root
        ) as (comp_fd, comp_resolved),
        pytest.raises(PermissionError, match="unreadable subdir"),
    ):
        list(_sheets._iter_companion_entries(comp, comp_fd, comp_resolved))
    assert events == [("enter", "nested"), ("exit", "nested")]


def test_offline_xls2xlsx_guards_refuse_network_and_escape_directly(
    tmp_path, monkeypatch
):
    """Runtime offline wrappers on xls2xlsx block fetches directly under conversion."""
    import urllib.request

    import requests
    import xls2xlsx.htmlxls2xlsx as htmlxls2xlsx_mod

    from ge_criteria import _sheets

    def forbid_network(*args, **kwargs):
        """Fail if any network library call reaches socket/HTTP layers."""
        raise AssertionError(f"unexpected network fetch: {args} {kwargs}")

    monkeypatch.setattr(requests, "get", forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", forbid_network)

    XLS2XLSX = _sheets._offline_xls2xlsx_factory()
    temp_root = tmp_path.resolve()
    outside = tmp_path.parent / "outside.htm"
    outside.write_text("bad", encoding="utf-8")

    with _sheets._active_xls_conversion(temp_root):
        with pytest.raises(_sheets.RefusedArtifact):
            htmlxls2xlsx_mod.CSSStyle.read("http://127.0.0.1:9/x.css")
        with pytest.raises(_sheets.RefusedArtifact):
            htmlxls2xlsx_mod.CSSStyle.read(str(outside))
        with pytest.raises(_sheets.RefusedArtifact):
            XLS2XLSX.read("http://127.0.0.1:9/book.xls")
        with pytest.raises(_sheets.RefusedArtifact):
            htmlxls2xlsx_mod.cssutils.parseString(
                '@import url("http://127.0.0.1:9/evil.css");', validate=False
            )
        with pytest.raises(_sheets.RefusedArtifact):
            htmlxls2xlsx_mod.cssutils.parseString(
                '@import url("file:///etc/passwd");', validate=False
            )

    # Prove non-.css stylesheets (<link href="styles.txt">) never fetch and refuse SSRF.
    ws = tmp_path / "ws_txt_css"
    ws.mkdir()
    comp = ws / "report_files"
    comp.mkdir()
    (ws / "report.xls").write_text(
        '<html><frameset><frame src="report_files/tabstrip.htm">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">Details</a></td></tr></table>',
        encoding="utf-8",
    )
    (comp / "styles.txt").write_text(
        '@import url("http://127.0.0.1:9/evil.css");', encoding="utf-8"
    )
    (comp / "sheet001.htm").write_text(
        '<link rel="stylesheet" href="styles.txt">'
        "<table><tr><td>safe-cell</td></tr></table>",
        encoding="utf-8",
    )
    with pytest.raises(_sheets.RefusedArtifact):
        _sheets.load_grid(ws, "report.xls", sheet="Details")

    # Local CSS @import staged inside the conversion dir resolves locally cleanly.
    local_comp = ws / "local_css_files"
    local_comp.mkdir()
    (local_comp / "local.css").write_text(
        ".accent { font-weight: bold; }", encoding="utf-8"
    )
    (ws / "local_css.xls").write_text(
        '<style>@import "local_css_files/local.css";</style>'
        '<table><tr><td class="accent">bold-cell</td></tr></table>',
        encoding="utf-8",
    )
    assert _sheets.load_grid(ws, "local_css.xls").rows == [["bold-cell"]]
    with _sheets._active_xls_conversion(ws.resolve()):
        imported_sheet = htmlxls2xlsx_mod.cssutils.parseString(
            '@import "local_css_files/local.css";', validate=False
        )
        nested = imported_sheet.cssRules[0].styleSheet.cssRules
        assert any(getattr(r, "selectorText", None) == ".accent" for r in nested)


def test_open_verified_artifact_closes_pinned_root_fd_on_exit(tmp_path, monkeypatch):
    """Exiting or failing open_verified_artifact releases the duplicated root_fd."""
    import errno
    import os

    from ge_criteria import _sheets

    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "book.xls"
    target.write_text("ok", encoding="utf-8")

    with _sheets.open_verified_artifact(ws, target, "book.xls") as opened:
        pinned_fd = opened.root_fd
        assert pinned_fd is not None
        assert os.fstat(pinned_fd).st_ino == ws.stat().st_ino
    assert opened.root_fd is None
    with pytest.raises(OSError) as exc_info:
        os.fstat(pinned_fd)
    assert exc_info.value.errno == errno.EBADF

    # Also verify failed open_regular after os.dup(root_fd) closes the duplicated fd.
    duplicated: list[int] = []
    real_dup = os.dup

    def track_dup(fd: int) -> int:
        """Record duplicated descriptor for post-failure close verification."""
        new_fd = real_dup(fd)
        duplicated.append(new_fd)
        return new_fd

    def fail_open_regular(*args, **kwargs):
        """Force ``open_regular`` refusal after ``os.dup`` runs."""
        raise _sheets.NotRegularFileError("forced regular-file refusal")

    monkeypatch.setattr(os, "dup", track_dup)
    monkeypatch.setattr(_sheets, "open_regular", fail_open_regular)
    with pytest.raises(_sheets.RefusedArtifact, match="forced regular-file refusal"):
        _sheets.open_verified_artifact(ws, target, "book.xls")
    assert len(duplicated) == 1
    with pytest.raises(OSError) as exc_info:
        os.fstat(duplicated[0])
    assert exc_info.value.errno == errno.EBADF


def test_html_xls_refuses_self_importing_css(tmp_path):
    """Self-referential staged CSS @import raises RefusedArtifact."""
    from ge_criteria import _sheets

    ws = tmp_path / "ws_self_cycle"
    ws.mkdir()
    comp = ws / "self_cycle_files"
    comp.mkdir()
    (comp / "self.css").write_text('@import "self.css";\n', encoding="utf-8")
    (ws / "self_cycle.xls").write_text(
        '<style>@import "self_cycle_files/self.css";</style>'
        "<table><tr><td>ok</td></tr></table>",
        encoding="utf-8",
    )

    with pytest.raises(_sheets.RefusedArtifact, match="cyclic CSS @import"):
        _sheets.load_grid(ws, "self_cycle.xls")


def test_html_xls_refuses_mutual_css_import_cycle(tmp_path):
    """Mutual two-file staged CSS @import cycle raises RefusedArtifact."""
    from ge_criteria import _sheets

    ws = tmp_path / "ws_mutual_cycle"
    ws.mkdir()
    comp = ws / "mutual_cycle_files"
    comp.mkdir()
    (comp / "a.css").write_text('@import "b.css";\n', encoding="utf-8")
    (comp / "b.css").write_text('@import "a.css";\n', encoding="utf-8")
    (ws / "mutual_cycle.xls").write_text(
        '<style>@import "mutual_cycle_files/a.css";</style>'
        "<table><tr><td>ok</td></tr></table>",
        encoding="utf-8",
    )

    with pytest.raises(_sheets.RefusedArtifact, match="cyclic CSS @import"):
        _sheets.load_grid(ws, "mutual_cycle.xls")


def test_html_xls_allows_diamond_css_import(tmp_path):
    """Non-cyclic diamond CSS @import graph succeeds without false cycle refusal."""
    from ge_criteria import _sheets

    ws = tmp_path / "ws_diamond"
    ws.mkdir()
    comp = ws / "diamond_files"
    comp.mkdir()
    (comp / "d.css").write_text(".accent { font-weight: bold; }\n", encoding="utf-8")
    (comp / "b.css").write_text('@import "d.css";\n', encoding="utf-8")
    (comp / "c.css").write_text('@import "d.css";\n', encoding="utf-8")
    (ws / "diamond.xls").write_text(
        '<style>@import "diamond_files/b.css"; @import "diamond_files/c.css";</style>'
        '<table><tr><td class="accent">diamond-ok</td></tr></table>',
        encoding="utf-8",
    )

    assert _sheets.load_grid(ws, "diamond.xls").rows == [["diamond-ok"]]


def test_html_xls_allows_shared_css_across_styles_and_sheets(tmp_path):
    """Shared CSS imported across multiple styles and sheets is allowed."""
    from ge_criteria import _sheets

    ws = tmp_path / "ws_shared"
    ws.mkdir()
    comp = ws / "shared_files"
    comp.mkdir()
    (comp / "common.css").write_text(".hdr { font-weight: bold; }\n", encoding="utf-8")
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="sheet001.htm">S1</a></td>'
        '<td><a href="sheet002.htm">S2</a></td></tr></table>',
        encoding="utf-8",
    )
    (comp / "sheet001.htm").write_text(
        '<style>@import "shared_files/common.css";</style>'
        '<style>@import "shared_files/common.css";</style>'
        "<table><tr><td>s1-ok</td></tr></table>",
        encoding="utf-8",
    )
    (comp / "sheet002.htm").write_text(
        '<style>@import "shared_files/common.css";</style>'
        "<table><tr><td>s2-ok</td></tr></table>",
        encoding="utf-8",
    )
    (ws / "shared.xls").write_text(
        '<html><frameset><frame src="shared_files/tabstrip.htm">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )

    assert _sheets.load_grid(ws, "shared.xls", sheet="S1").rows == [["s1-ok"]]
    assert _sheets.load_grid(ws, "shared.xls", sheet="S2").rows == [["s2-ok"]]


def _build_mht_bytes(parts: list[tuple[str, str, bytes | str]]) -> bytes:
    """Build a multipart/related MHT payload with explicit Content-Location parts."""
    from email.message import EmailMessage

    outer = EmailMessage()
    outer["MIME-Version"] = "1.0"
    outer.make_related()
    for location, content_type, payload in parts:
        part = EmailMessage()
        maintype, subtype = content_type.split("/", 1)
        if isinstance(payload, bytes):
            part.set_content(payload, maintype=maintype, subtype=subtype)
        else:
            part.set_content(payload, subtype=subtype)
        part["Content-Location"] = location
        outer.attach(part)
    return outer.as_bytes()


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_html_xls_refuses_bom_or_utf16_companion_mht_write_escape(
    tmp_path, monkeypatch, encoding
):
    """BOM/UTF-16 encoded companion MHT cannot bypass preflight and escape root."""
    import contextlib

    from ge_criteria import _sheets

    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()
    priv_dir = stage_dir / "priv"

    @contextlib.contextmanager
    def bounded_temp_dir():
        """Stage inside *tmp_path* so traversal escape stays isolated."""
        priv_dir.mkdir(exist_ok=True)
        yield priv_dir

    monkeypatch.setattr(_sheets, "private_temp_dir", bounded_temp_dir)

    ws = tmp_path / "ws"
    ws.mkdir()
    comp = ws / "book_files"
    comp.mkdir()
    (comp / "tabstrip.htm").write_text(
        '<table><tr><td><a href="comp.bin">S1</a></td></tr></table>',
        encoding="utf-8",
    )
    inner_mht = _build_mht_bytes(
        [("../../escaped.txt", "text/html", "<table><tr><td>pwn</td></tr></table>")]
    )
    (comp / "comp.bin").write_bytes(inner_mht.decode("ascii").encode(encoding))
    (ws / "book.xls").write_text(
        '<html><frameset><frame src="book_files/tabstrip.htm">'
        "</frameset><table></table></html>",
        encoding="utf-8",
    )

    try:
        with pytest.raises(_sheets.RefusedArtifact):
            _sheets.load_grid(ws, "book.xls", sheet="S1")
    finally:
        assert not (stage_dir / "escaped.txt").exists()


def test_mht_xls_refuses_nested_mht_write_escape(tmp_path, monkeypatch):
    """Nested MHT payload inside an outer MHT cannot unpack outside staging root."""
    import contextlib

    from ge_criteria import _sheets

    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()
    priv_dir = stage_dir / "priv"

    @contextlib.contextmanager
    def bounded_temp_dir():
        """Stage inside *tmp_path* so traversal escape stays isolated."""
        priv_dir.mkdir(exist_ok=True)
        yield priv_dir

    monkeypatch.setattr(_sheets, "private_temp_dir", bounded_temp_dir)

    ws = tmp_path / "ws"
    ws.mkdir()
    nested = _build_mht_bytes(
        [("../escaped_nested.txt", "text/html", "<table><tr><td>pwn</td></tr></table>")]
    )
    outer = _build_mht_bytes(
        [
            (
                "book.htm",
                "text/html",
                '<html><frameset><frame src="tabstrip.htm">'
                "</frameset><table></table></html>",
            ),
            (
                "tabstrip.htm",
                "text/html",
                '<table><tr><td><a href="inner.mht">S1</a></td></tr></table>',
            ),
            ("inner.mht", "application/octet-stream", nested),
        ]
    )
    (ws / "outer.xls").write_bytes(outer)

    try:
        with pytest.raises(_sheets.RefusedArtifact):
            _sheets.load_grid(ws, "outer.xls", sheet="S1")
    finally:
        assert not (stage_dir / "escaped_nested.txt").exists()


def test_mht_xls_normal_converts(tmp_path):
    """Valid local MHT workbook stages, validates, and converts to grid values."""
    from ge_criteria import _sheets

    ws = tmp_path / "ws"
    ws.mkdir()
    mht = _build_mht_bytes(
        [
            (
                "book.htm",
                "text/html",
                '<html><frameset><frame src="book_files/tabstrip.htm">'
                "</frameset><table></table></html>",
            ),
            (
                "book_files/tabstrip.htm",
                "text/html",
                '<table><tr><td><a href="sheet001.htm">Summary</a></td></tr></table>',
            ),
            (
                "book_files/sheet001.htm",
                "text/html",
                "<table><tr><td>ok-mht</td></tr></table>",
            ),
        ]
    )
    (ws / "normal.xls").write_bytes(mht)

    assert _sheets.load_grid(ws, "normal.xls", sheet="Summary").rows == [["ok-mht"]]


@pytest.mark.parametrize(
    "escape_loc", ["../direct_escaped.txt", "../newdir/direct_escaped.txt"]
)
def test_offline_xls2xlsx_write_guards_block_mht_escapes_directly(tmp_path, escape_loc):
    """Runtime write/mkdir guards reject MHT traversal even without preflight."""
    import xls2xlsx.htmlxls2xlsx as htmlxls2xlsx_mod

    from ge_criteria import _sheets

    _sheets._offline_xls2xlsx_factory()
    stage = tmp_path / "stage"
    temp_root = (stage / "priv").resolve()
    temp_root.mkdir(parents=True)
    mht_file = temp_root / "source.xls"
    mht_file.write_bytes(
        _build_mht_bytes(
            [(escape_loc, "text/html", "<table><tr><td>pwn</td></tr></table>")]
        )
    )

    with (
        _sheets._active_xls_conversion(temp_root),
        pytest.raises(_sheets.RefusedArtifact),
    ):
        htmlxls2xlsx_mod.HTMLXLS2XLSX(str(mht_file), dirname=str(temp_root))
    assert not (stage / "direct_escaped.txt").exists()
    assert not (stage / "newdir").exists()


def test_offline_os_makedirs_normalizes_canceling_dotdot(tmp_path):
    """Canceling .. segments in makedirs never create parent dirs outside root."""
    import xls2xlsx.htmlxls2xlsx as htmlxls2xlsx_mod

    from ge_criteria import _sheets

    _sheets._offline_xls2xlsx_factory()
    stage = tmp_path / "stage"
    temp_root = (stage / "priv").resolve()
    temp_root.mkdir(parents=True)
    canceling = f"{temp_root}/../outside/../priv/sub"

    with _sheets._active_xls_conversion(temp_root):
        htmlxls2xlsx_mod.os.makedirs(canceling, exist_ok=True)
    assert (temp_root / "sub").is_dir()
    assert not (stage / "outside").exists()


def test_html_xls_converts_when_fontnames_cache_is_absent(tmp_path, monkeypatch):
    """Cold xls2xlsx FontUtils cache write succeeds while MHT writes stay confined."""
    import os

    import xls2xlsx.htmlxls2xlsx as htmlxls2xlsx_mod

    from ge_criteria import _sheets

    pkg_dir = tmp_path / "xls2xlsx_pkg"
    pkg_dir.mkdir()
    monkeypatch.setattr(htmlxls2xlsx_mod, "__file__", str(pkg_dir / "htmlxls2xlsx.py"))
    monkeypatch.setattr(htmlxls2xlsx_mod.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "no_fonts"))

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "cold.xls").write_text("<table><tr><td>cold-font</td></tr></table>")

    assert _sheets.load_grid(ws, "cold.xls").rows == [["cold-font"]]
    font_cache = (pkg_dir / "fontnames.yaml").resolve()
    assert font_cache.is_file()

    # Adversarial MHT write targeting fontnames.yaml outside FontUtils stays refused.
    rel_to_cache = os.path.relpath(font_cache, tmp_path / "priv")
    priv = (tmp_path / "priv").resolve()
    priv.mkdir()
    mht_file = priv / "evil.xls"
    mht_file.write_bytes(
        _build_mht_bytes(
            [(rel_to_cache, "text/html", "<table><tr><td>pwn</td></tr></table>")]
        )
    )
    _sheets._offline_xls2xlsx_factory()
    with (
        _sheets._active_xls_conversion(priv),
        pytest.raises(_sheets.RefusedArtifact),
    ):
        htmlxls2xlsx_mod.HTMLXLS2XLSX(str(mht_file), dirname=str(priv))


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_validate_staged_xls_tree_refuses_encoded_source_mht_before_conversion(
    tmp_path, encoding
):
    """Preflight decodes BOM/UTF-16 primary MHT sources before conversion starts."""
    from ge_criteria import _sheets

    temp_dir = tmp_path / "stage"
    temp_dir.mkdir()
    source = temp_dir / "source.xls"
    encoded = (
        _build_mht_bytes(
            [("../escaped.txt", "text/html", "<table><tr><td>pwn</td></tr></table>")]
        )
        .decode("ascii")
        .encode(encoding)
    )
    source.write_bytes(encoded)

    with pytest.raises(_sheets.RefusedArtifact, match="MHT part path escapes"):
        _sheets._validate_staged_xls_tree(
            temp_dir, source, temp_dir / "converted.xlsx", "source.xls"
        )


def _make_minimal_biff_xls(cell_text: str) -> bytes:
    """Build a minimal valid OLE2 BIFF8 .xls readable by xlrd."""
    import struct

    def rec(opcode: int, data: bytes = b"") -> bytes:
        """Encode one BIFF8 record header and payload."""
        return struct.pack("<HH", opcode, len(data)) + data

    encoded = cell_text.encode("utf-16-le")
    ws = bytearray(rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 0)))
    ws += rec(0x0204, struct.pack("<HHHHB", 0, 0, 0, len(cell_text), 1) + encoded)
    ws += rec(0x000A)

    pre = bytearray(rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 0, 0, 0)))
    pre += rec(0x0042, struct.pack("<H", 1200))
    pre += rec(
        0x003D, struct.pack("<HHHHHH", 0, 0, 0, 0, 0x38, 0) + b"\x01" + b"\x00" * 5
    )
    pre += rec(
        0x0031,
        struct.pack("<HHHHHBBBB", 200, 0, 0x7FFF, 400, 0, 0, 0, 0, 0)
        + b"\x05\x00Arial",
    )
    pre += rec(0x00E0, struct.pack("<HHHIIHHHHH", 0, 0, 0xFFF5, 0, 0, 0, 0, 0, 0, 0))
    sheet_name = "Sheet1".encode("utf-16-le")
    dummy_bs = rec(0x0085, struct.pack("<IBBBB", 0, 0, 0, 6, 1) + sheet_name)
    wb_end = rec(0x000A)
    ws_offset = len(pre) + len(dummy_bs) + len(wb_end)
    bs = rec(0x0085, struct.pack("<IBBBB", ws_offset, 0, 0, 6, 1) + sheet_name)
    stream = bytes(pre + bs + wb_end + ws)

    pad_len = ((len(stream) + 4095) // 4096) * 4096
    padded = stream.ljust(pad_len, b"\x00")
    wb_sectors = pad_len // 512
    hdr = bytearray(512)
    hdr[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<HHHHHH", hdr, 24, 0x003E, 0x0003, 0xFFFE, 9, 6, 0)
    struct.pack_into("<IIIIIIiI", hdr, 44, 1, 1, 0, 4096, -2 & 0xFFFFFFFF, 0, -2, 0)
    struct.pack_into("<I", hdr, 76, 0)
    for idx in range(1, 109):
        struct.pack_into("<i", hdr, 76 + 4 * idx, -1)
    fat = bytearray(b"\xff" * 512)
    struct.pack_into("<i", fat, 0, -3)
    struct.pack_into("<i", fat, 4, -2)
    for sec in range(wb_sectors):
        nxt = -2 if sec == wb_sectors - 1 else (2 + sec + 1)
        struct.pack_into("<i", fat, 4 * (2 + sec), nxt)
    dsec = bytearray(512)
    root_name = "Root Entry".encode("utf-16-le")
    dsec[0 : len(root_name)] = root_name
    struct.pack_into("<HBBiii", dsec, 64, len(root_name) + 2, 5, 1, -1, -1, 1)
    struct.pack_into("<iI", dsec, 116, -2, 0)
    wb_name = "Workbook".encode("utf-16-le")
    dsec[128 : 128 + len(wb_name)] = wb_name
    struct.pack_into("<HBBiii", dsec, 128 + 64, len(wb_name) + 2, 2, 1, -1, -1, -1)
    struct.pack_into("<iI", dsec, 128 + 116, 2, pad_len)
    return bytes(hdr + fat + dsec + padded)


def test_native_biff_xls_converts_when_package_dir_is_read_only(tmp_path, monkeypatch):
    """Native OLE2/BIFF .xls converts even when site-packages is read-only."""
    import xls2xlsx.htmlxls2xlsx as htmlxls2xlsx_mod

    from ge_criteria import _sheets

    pkg_dir = tmp_path / "ro_pkg"
    pkg_dir.mkdir()
    pkg_dir.chmod(0o555)
    monkeypatch.setattr(htmlxls2xlsx_mod, "__file__", str(pkg_dir / "htmlxls2xlsx.py"))
    monkeypatch.setattr(htmlxls2xlsx_mod.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "no_fonts"))

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "native.xls").write_bytes(_make_minimal_biff_xls("native-biff"))

    try:
        assert _sheets.load_grid(ws, "native.xls").rows == [["native-biff"]]
    finally:
        pkg_dir.chmod(0o755)
