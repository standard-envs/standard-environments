"""Spreadsheet loading and cell-reference parsing.

Ported from ``archipelago/grading/runner/evals/spreadsheet_verifier`` with two
deliberate changes:

1. The legacy code read from a zip archive of agent outputs. Rewardkit hands
   criteria a real workspace directory, so paths resolve against that instead.
2. The legacy code silently returned an empty grid when a sheet was missing,
   which made a typo'd ``sheet_name`` look like a failing task rather than a
   broken rubric. Missing sheets now raise so the author sees it.

``.xls`` is converted through xls2xlsx rather than read with xlrd directly,
because formatting checks need openpyxl style objects and xlrd cannot supply
them.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from ._evidence import artifact_refusal

#: Finds a criterion's file in the workspace: the agent's output or a rubric reference.
Resolver = Callable[[Path, str], Path]

EXCEL_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls"})
SUPPORTED_SUFFIXES = frozenset({".csv", ".tsv", *EXCEL_SUFFIXES})

_CELL_RE = re.compile(r"^([A-Za-z]{1,3})(\d+)$")


class SheetError(ValueError):
    """Raised when a workbook, sheet, or cell reference cannot be resolved."""


class MissingArtifact(SheetError):
    """Raised when the file a criterion grades does not exist in the workspace.

    Distinct from every other error here because it is not an authoring bug:
    the agent simply did not produce the file. See
    :func:`ge_criteria._missing.missing_artifact_fails` for why that
    distinction is load-bearing.
    """


class RefusedArtifact(MissingArtifact):
    """The agent's file is a link, escapes the workspace or is not a file."""


@dataclass(frozen=True)
class Cell:
    """A parsed cell address. ``column`` is letters, ``row`` is 1-based."""

    column: str
    row: int

    @property
    def column_index(self) -> int:
        """0-based column index. ``A`` -> 0, ``AA`` -> 26."""
        result = 0
        for char in self.column:
            result = result * 26 + (ord(char) - ord("A") + 1)
        return result - 1

    def __str__(self) -> str:
        return f"{self.column}{self.row}"


@dataclass
class Grid:
    """A sheet as a list of rows, indexed the way Excel references it."""

    rows: list[list[Any]] = field(default_factory=list)

    def value_at(self, cell: Cell) -> Any:
        """Return the value at *cell*, or None when out of bounds.

        Out-of-bounds reads return None rather than raising: a check for
        ``is_empty`` on a cell past the end of the data is a legitimate
        question with the answer "yes".
        """
        row_idx = cell.row - 1
        if not 0 <= row_idx < len(self.rows):
            return None
        row = self.rows[row_idx]
        col_idx = cell.column_index
        if not 0 <= col_idx < len(row):
            return None
        return row[col_idx]


def column_letters(index: int) -> str:
    """Convert a 0-based column index back to Excel letters."""
    result = ""
    index += 1
    while index > 0:
        index -= 1
        result = chr(ord("A") + (index % 26)) + result
        index //= 26
    return result


def parse_cell(ref: str) -> Cell:
    """Parse a single cell reference such as ``A1`` or ``AA100``.

    Sheet-qualified references (``Sheet1!A1``) are rejected on purpose: the
    sheet belongs in the criterion's ``sheet`` argument, so that one rubric
    cannot disagree with itself about which sheet it is grading.
    """
    ref = ref.strip()
    if "!" in ref:
        raise SheetError(
            f"sheet-qualified reference {ref!r} is not supported; "
            "pass the sheet via the `sheet` argument and use a plain ref like 'A1'"
        )
    match = _CELL_RE.match(ref)
    if not match:
        raise SheetError(f"invalid cell reference {ref!r}")
    row = int(match.group(2))
    if row < 1:
        raise SheetError(f"invalid cell reference {ref!r}: row must be >= 1")
    return Cell(column=match.group(1).upper(), row=row)


def parse_range(ref: str) -> list[Cell]:
    """Expand ``A1``, ``A1:B10`` into the list of cells it covers.

    Bounds are normalised, so ``B10:A1`` expands the same as ``A1:B10``.
    """
    ref = ref.strip()
    if ":" not in ref:
        return [parse_cell(ref)]

    start_ref, _, end_ref = ref.partition(":")
    start, end = parse_cell(start_ref), parse_cell(end_ref)

    lo_col, hi_col = sorted((start.column_index, end.column_index))
    lo_row, hi_row = sorted((start.row, end.row))

    return [
        Cell(column=column_letters(col), row=row)
        for row in range(lo_row, hi_row + 1)
        for col in range(lo_col, hi_col + 1)
    ]


def resolve_reference(workspace: Path, path: str) -> Path:
    """Find *path* in *workspace*, accepting a glob; rubric references use it as is.

    Agent output filenames are often only known by shape (``report_*.xlsx``),
    which is the "artifact selection" the legacy suite handled with a
    ``file_pattern`` field. A glob that matches several files resolves to the
    lexicographically first, so grading stays deterministic.
    """
    candidate = workspace / path
    if candidate.exists():
        return candidate

    matches = sorted(workspace.glob(path))
    if not matches:
        raise MissingArtifact(f"no file in workspace matching {path!r}")
    return matches[0]


def resolve_artifact(workspace: Path, path: str) -> Path:
    """Resolve the agent's output *path*, refusing links, escapes and non-files."""
    # A glob lands on its first match and a link there fails the criterion: skipping
    # it would pick a different file than the rubric's path names (STA-82 review).
    target = resolve_reference(workspace, path)
    reason = artifact_refusal(target, workspace)
    if reason is not None:
        raise RefusedArtifact(f"agent artifact {path!r} refused: {reason}")
    return target


def load_grid(workspace: Path, path: str, sheet: str | None = None) -> Grid:
    """Load a CSV/TSV/Excel file as a :class:`Grid` of computed values.

    Excel files are read with ``data_only=True``, so a formula cell yields its
    cached result. Checking the formula text itself is what
    :func:`load_workbook` and the formatting criteria are for.
    """
    target = resolve_artifact(workspace, path)
    suffix = target.suffix.lower()

    if suffix not in SUPPORTED_SUFFIXES:
        raise SheetError(
            f"unsupported spreadsheet type {suffix!r} for {target.name}; "
            f"expected one of {sorted(SUPPORTED_SUFFIXES)}"
        )

    if suffix in {".csv", ".tsv"}:
        return _load_delimited(target, delimiter="\t" if suffix == ".tsv" else ",")
    return _load_excel_values(target, sheet)


def _load_delimited(target: Path, delimiter: str) -> Grid:
    text = _read_text(target)
    reader = csv.reader(text.splitlines(), delimiter=delimiter)
    return Grid(rows=[[_coerce(cell) for cell in row] for row in reader])


def _read_text(target: Path) -> str:
    """Read text, trying the encodings that real-world CSV exports use."""
    raw = target.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _coerce(value: str) -> Any:
    """Turn a CSV string into an int or float when it round-trips cleanly."""
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def _load_excel_values(target: Path, sheet: str | None) -> Grid:
    from openpyxl import load_workbook

    source = _as_xlsx(target)
    workbook = load_workbook(source, data_only=True, read_only=True)
    try:
        worksheet = _pick_sheet(workbook, sheet, target.name)
        return Grid(rows=[list(row) for row in worksheet.iter_rows(values_only=True)])
    finally:
        workbook.close()


def load_workbook_styled(workspace: Path, path: str, sheet: str | None = None):
    """Load a worksheet with styles and formulas intact.

    Returns ``(workbook, worksheet)``. Unlike :func:`load_grid` this keeps
    ``data_only=False``, which is the only way to see formula text, and avoids
    read-only mode, which strips the style objects the formatting checks need.
    """
    from openpyxl import load_workbook

    target = resolve_artifact(workspace, path)
    if target.suffix.lower() not in EXCEL_SUFFIXES:
        raise SheetError(
            f"formatting checks require an Excel file, got {target.suffix!r}"
        )

    workbook = load_workbook(_as_xlsx(target), data_only=False)
    return workbook, _pick_sheet(workbook, sheet, target.name)


def _pick_sheet(workbook: Any, sheet: str | None, filename: str):
    """Select a worksheet by name, defaulting to the first by position.

    Defaulting to ``worksheets[0]`` rather than ``workbook.active`` is
    deliberate: ``active`` is whichever sheet was last viewed when the file was
    saved, which makes grading depend on the author's scroll position.
    """
    if sheet is not None:
        if sheet not in workbook.sheetnames:
            raise SheetError(
                f"sheet {sheet!r} not found in {filename}; "
                f"available: {workbook.sheetnames}"
            )
        return workbook[sheet]
    if not workbook.worksheets:
        raise SheetError(f"{filename} contains no worksheets")
    return workbook.worksheets[0]


@lru_cache(maxsize=32)
def _convert_xls(source: str, mtime: float) -> Path:
    """Convert a legacy ``.xls`` to ``.xlsx`` beside it, cached per file version.

    ``mtime`` is part of the cache key so a rewritten file is reconverted
    rather than served stale.
    """
    from xls2xlsx import XLS2XLSX

    src = Path(source)
    destination = src.with_suffix(".ge-converted.xlsx")
    XLS2XLSX(str(src)).to_xlsx(str(destination))
    return destination


def _as_xlsx(target: Path) -> Path:
    """Return an openpyxl-readable path, converting ``.xls`` if needed."""
    if target.suffix.lower() != ".xls":
        return target
    return _convert_xls(str(target), target.stat().st_mtime)
