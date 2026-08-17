"""Spreadsheet criteria -- the port of ``spreadsheet_verifier`` (14 check types).

The legacy verifier was one monolithic entry point driven by a
``verifier_values`` dict that encoded the check type as a string prefix
(``value_greater_than``, ``formatting_bold``). It returned a rich result object
describing every sub-check.

Rewardkit cannot take that shape: a criterion may only return ``bool``, ``int``
or ``float`` (``rewardkit/reward.py``). Rather than flatten the detail away,
the port inverts the structure -- **each check is its own criterion**. Ten value
operators collapse into one parameterised criterion because they differ only in
the comparison, while the four formatting properties stay separate because they
read different parts of the cell. Per-check reporting, weighting, and
aggregation then come from rewardkit's own machinery instead of ours.

Usage in a task's ``tests/`` directory::

    import rewardkit as rk
    import ge_criteria  # registers these criteria

    rk.sheet_cell_matches("out.xlsx", "B2", op="equals_number", expected=42)
    rk.sheet_cell_matches("out.xlsx", "C2:C50", op="not_empty", mode="ratio")
    rk.sheet_bold("out.xlsx", "A1:D1", bold=True)
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rewardkit import criterion

from ._compare import compare
from ._missing import missing_artifact_fails
from ._sheets import SheetError, load_grid, load_workbook_styled, parse_range


def _score(results: list[bool], mode: str) -> bool | float:
    """Reduce per-cell outcomes to a criterion score.

    ``all`` is the strict reading and the default. ``ratio`` awards partial
    credit across a range, which is what makes a 50-row column a useful
    gradient rather than a single cliff.
    """
    if not results:
        return False
    if mode == "all":
        return all(results)
    if mode == "any":
        return any(results)
    if mode == "ratio":
        return sum(results) / len(results)
    raise SheetError(f"unknown mode {mode!r}; expected 'all', 'any', or 'ratio'")


@criterion(
    description="{path}[{cell}] {op} expected={expected} min={minimum} max={maximum}",
    shared=True,
)
@missing_artifact_fails
def sheet_cell_matches(
    workspace: Path,
    path: str,
    cell: str,
    op: str = "exact_match",
    expected: Any = None,
    minimum: float | None = None,
    maximum: float | None = None,
    sheet: str | None = None,
    case_sensitive: bool = False,
    mode: str = "all",
) -> bool | float:
    """Check cell values in a CSV, TSV, or Excel file.

    Covers all ten legacy value check types through ``op``.

    Args:
        path: File inside the workspace. May be a glob (``report_*.xlsx``);
            the lexicographically first match wins.
        cell: A cell (``B2``) or a range (``B2:B50``). Ranges are checked
            cell by cell and reduced by ``mode``.
        op: One of ``exact_match``, ``contains``, ``not_contains``, ``regex``,
            ``equals_number``, ``greater_than``, ``less_than``, ``between``,
            ``not_empty``, ``is_empty``.
        expected: Operand for the text operators and ``equals_number``.
        minimum: Lower bound for ``greater_than`` and ``between``.
        maximum: Upper bound for ``less_than`` and ``between``.
        sheet: Worksheet name. Defaults to the first sheet by position.
        case_sensitive: Whether text comparison respects case.
        mode: ``all`` (default), ``any``, or ``ratio`` for partial credit.

    Returns:
        ``bool`` for ``all``/``any``, ``float`` in [0, 1] for ``ratio``.

    Formula cells are read as their cached computed value. To assert the
    formula text itself, use :func:`sheet_formula_equals`.
    """
    grid = load_grid(workspace, path, sheet)
    results = [
        compare(
            grid.value_at(target),
            op,
            expected=expected,
            minimum=minimum,
            maximum=maximum,
            case_sensitive=case_sensitive,
        )
        for target in parse_range(cell)
    ]
    return _score(results, mode)


def _check_cells(
    workspace: Path,
    path: str,
    cell: str,
    sheet: str | None,
    mode: str,
    predicate: Callable[[Any], bool],
) -> bool | float:
    """Apply *predicate* to each styled cell in *cell* and reduce by *mode*."""
    workbook, worksheet = load_workbook_styled(workspace, path, sheet)
    try:
        results = [predicate(worksheet[str(target)]) for target in parse_range(cell)]
    finally:
        workbook.close()
    return _score(results, mode)


@criterion(description="{path}[{cell}] fill color is {color}", shared=True)
@missing_artifact_fails
def sheet_fill_color(
    workspace: Path,
    path: str,
    cell: str,
    color: str,
    sheet: str | None = None,
    mode: str = "all",
) -> bool | float:
    """Check the background (highlight) color of cells.

    Args:
        color: Hex with or without a leading ``#`` (``FFFF00``, ``#FFFF00``),
            or a theme reference in the form ``theme:<index>:<tint>`` for
            colors the workbook stores by theme rather than by RGB.

    Only solid fills report a color; a gradient or absent fill compares as
    None and therefore fails any concrete expectation.
    """
    return _check_cells(
        workspace,
        path,
        cell,
        sheet,
        mode,
        lambda c: _colors_match(_fill_color(c), color),
    )


@criterion(description="{path}[{cell}] font color is {color}", shared=True)
@missing_artifact_fails
def sheet_font_color(
    workspace: Path,
    path: str,
    cell: str,
    color: str,
    sheet: str | None = None,
    mode: str = "all",
) -> bool | float:
    """Check the text color of cells. Accepts the same color forms as
    :func:`sheet_fill_color`."""
    return _check_cells(
        workspace,
        path,
        cell,
        sheet,
        mode,
        lambda c: _colors_match(_font_color(c), color),
    )


@criterion(description="{path}[{cell}] bold is {bold}", shared=True)
@missing_artifact_fails
def sheet_bold(
    workspace: Path,
    path: str,
    cell: str,
    bold: bool = True,
    sheet: str | None = None,
    mode: str = "all",
) -> bool | float:
    """Check whether cells are bold. Pass ``bold=False`` to assert not-bold."""
    return _check_cells(
        workspace,
        path,
        cell,
        sheet,
        mode,
        lambda c: (bool(c.font.bold) if c.font else False) == bold,
    )


@criterion(description="{path}[{cell}] formula is {formula}", shared=True)
@missing_artifact_fails
def sheet_formula_equals(
    workspace: Path,
    path: str,
    cell: str,
    formula: str,
    sheet: str | None = None,
    mode: str = "all",
) -> bool | float:
    """Check the formula text of cells.

    Comparison normalises case, whitespace, and the leading ``=``, so
    ``=SUM(A1:A9)`` matches ``sum( A1:A9 )``. It does not normalise
    semantics: ``A1+A2`` will not match ``SUM(A1:A2)``.
    """
    return _check_cells(
        workspace,
        path,
        cell,
        sheet,
        mode,
        lambda c: _formulas_match(_formula(c), formula),
    )


@criterion(description="{path} has sheet {sheet}", shared=True)
@missing_artifact_fails
def sheet_exists(workspace: Path, path: str, sheet: str) -> bool:
    """Check that a workbook contains a worksheet named *sheet*."""
    try:
        workbook, _ = load_workbook_styled(workspace, path, sheet)
    except SheetError:
        return False
    workbook.close()
    return True


@criterion(description="{path} row count {op} {expected}", shared=True)
@missing_artifact_fails
def sheet_row_count(
    workspace: Path,
    path: str,
    expected: int,
    op: str = "equals_number",
    sheet: str | None = None,
    ignore_blank: bool = True,
) -> bool:
    """Check how many rows a sheet holds.

    Args:
        op: Any numeric operator from :func:`sheet_cell_matches`. With
            ``greater_than``/``less_than``/``between`` the bound comes from
            *expected*, so a single argument covers every comparison.
        ignore_blank: Skip rows where every cell is empty. Excel commonly
            reports trailing blank rows that were merely visited.
    """
    from ._compare import is_empty

    grid = load_grid(workspace, path, sheet)
    rows = grid.rows
    if ignore_blank:
        rows = [row for row in rows if not all(is_empty(value) for value in row)]

    return bool(
        compare(
            len(rows),
            op,
            expected=expected,
            minimum=float(expected),
            maximum=float(expected),
        )
    )


# --- style readers -----------------------------------------------------------
# Kept as free functions rather than methods so the color/formula normalisation
# can be unit-tested without constructing a workbook.

_WHITESPACE_RE = re.compile(r"\s+")


def _color_hex(color: Any) -> str | None:
    """Render an openpyxl Color as a comparable string, or None."""
    if color is None:
        return None

    if color.type == "rgb" and color.rgb:
        rgb = str(color.rgb)
        # openpyxl stores ARGB; drop the alpha channel for comparison.
        return f"#{rgb[2:]}" if len(rgb) == 8 else f"#{rgb}"

    if color.type == "indexed" and color.indexed is not None:
        from openpyxl.styles.colors import COLOR_INDEX

        try:
            entry = COLOR_INDEX[int(color.indexed)]
        except (ValueError, IndexError):
            return None
        if not entry or entry == "00000000":
            return None
        return f"#{entry[2:]}" if len(entry) == 8 else f"#{entry}"

    if color.type == "theme" and color.theme is not None:
        return f"theme:{color.theme}:{(color.tint or 0):.2f}"

    return None


def _normalize_color(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value.startswith("theme:"):
        return value
    return value.lstrip("#").upper()


def _colors_match(actual: str | None, expected: str | None) -> bool:
    return _normalize_color(actual) == _normalize_color(expected)


def _fill_color(cell: Any) -> str | None:
    fill = cell.fill
    if fill is None or fill.fill_type != "solid":
        return None
    return _color_hex(fill.fgColor)


def _font_color(cell: Any) -> str | None:
    if cell.font is None:
        return None
    return _color_hex(cell.font.color)


def _formula(cell: Any) -> str | None:
    if cell.value is None:
        return None
    text = str(cell.value)
    if cell.data_type == "f" or text.startswith("="):
        return text if text.startswith("=") else f"={text}"
    return None


def _normalize_formula(value: str | None) -> str | None:
    if value is None:
        return None
    return _WHITESPACE_RE.sub("", value.strip().lstrip("=").upper())


def _formulas_match(actual: str | None, expected: str | None) -> bool:
    return _normalize_formula(actual) == _normalize_formula(expected)


__all__ = [
    "sheet_bold",
    "sheet_cell_matches",
    "sheet_exists",
    "sheet_fill_color",
    "sheet_font_color",
    "sheet_formula_equals",
    "sheet_row_count",
]
