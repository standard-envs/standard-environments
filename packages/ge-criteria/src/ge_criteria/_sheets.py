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

import contextlib
import contextvars
import csv
import errno
import hashlib
import io
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from ._evidence import (
    NotRegularFileError,
    OpenedArtifact,
    artifact_refusal,
    open_directory,
    open_regular,
    open_regular_at,
    open_root_dir,
    private_temp_dir,
)

#: Finds a criterion's file in the workspace: the agent's output or a rubric reference.
Resolver = Callable[[Path, str], OpenedArtifact]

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
    """The agent's file is a link, escapes the workspace or is not a file.

    It is a ``MissingArtifact``, so the criterion scores 0.0 instead of erroring.
    """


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


def _resolve_path(workspace: Path, path: str) -> Path:
    """Return *path* in *workspace*, taking the first lexicographical glob match."""
    candidate = workspace / path
    if candidate.exists():
        return candidate

    matches = sorted(workspace.glob(path))
    if not matches:
        raise MissingArtifact(f"no file in workspace matching {path!r}")
    return matches[0]


def resolve_reference(workspace: Path, path: str) -> OpenedArtifact:
    """Open rubric reference *path* in *workspace* without agent artifact limits."""
    target = _resolve_path(workspace, path)
    return OpenedArtifact(target, target.open("rb"))


def open_verified_artifact(workspace: Path, target: Path, label: str) -> OpenedArtifact:
    """Validate and open an existing workspace path with ``O_NOFOLLOW`` + ``fstat``."""
    try:
        with open_root_dir(workspace) as (resolved_root, root_fd):
            reason = artifact_refusal(target, workspace)
            if reason is not None:
                raise RefusedArtifact(f"agent artifact {label!r} refused: {reason}")
            # Pin workspace fd before validation so root swaps cannot redirect open.
            return OpenedArtifact(
                target,
                open_regular(
                    target, root=workspace, root_fd=root_fd, resolved_root=resolved_root
                ),
            )
    except NotRegularFileError as exc:
        raise RefusedArtifact(f"agent artifact {label!r} refused: {exc}") from exc
    except FileNotFoundError as exc:
        raise MissingArtifact(f"no file in workspace matching {label!r}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RefusedArtifact(
                f"agent artifact {label!r} refused: symbolic links are not allowed"
            ) from exc
        raise


def resolve_artifact(workspace: Path, path: str) -> OpenedArtifact:
    """Open the agent's output *path*, refusing links, escapes and non-files."""
    # A glob lands on its first match and a link there fails the criterion: skipping
    # it would pick a different file than the rubric's path names.
    return open_verified_artifact(workspace, _resolve_path(workspace, path), path)


def load_grid(workspace: Path, path: str, sheet: str | None = None) -> Grid:
    """Load a CSV/TSV/Excel file as a :class:`Grid` of computed values.

    Excel files are read with ``data_only=True``, so a formula cell yields its
    cached result. Checking the formula text itself is what
    :func:`load_workbook` and the formatting criteria are for.
    """
    with resolve_artifact(workspace, path) as artifact:
        suffix = artifact.suffix.lower()

        if suffix not in SUPPORTED_SUFFIXES:
            raise SheetError(
                f"unsupported spreadsheet type {suffix!r} for {artifact.name}; "
                f"expected one of {sorted(SUPPORTED_SUFFIXES)}"
            )

        if suffix in {".csv", ".tsv"}:
            return _load_delimited(
                artifact, delimiter="\t" if suffix == ".tsv" else ","
            )
        return _load_excel_values(workspace, artifact, sheet)


def _load_delimited(artifact: OpenedArtifact, delimiter: str) -> Grid:
    """Stream delimited rows from *artifact*, falling back across encodings."""
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            with io.TextIOWrapper(
                artifact.stream(), encoding=encoding, newline=""
            ) as text:
                return Grid(
                    rows=[
                        [_coerce(cell) for cell in row]
                        for row in csv.reader(text, delimiter=delimiter)
                    ]
                )
        except UnicodeDecodeError:
            continue
    with io.TextIOWrapper(
        artifact.stream(), encoding="utf-8", errors="replace", newline=""
    ) as text:
        return Grid(
            rows=[
                [_coerce(cell) for cell in row]
                for row in csv.reader(text, delimiter=delimiter)
            ]
        )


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


def _load_excel_values(
    workspace: Path, artifact: OpenedArtifact, sheet: str | None
) -> Grid:
    """Read evaluated cell values from an Excel *artifact* stream into a ``Grid``."""
    from openpyxl import load_workbook

    with _xlsx_stream(artifact, workspace) as stream:
        workbook = load_workbook(stream, data_only=True, read_only=True)
        try:
            worksheet = _pick_sheet(workbook, sheet, artifact.name)
            return Grid(
                rows=[list(row) for row in worksheet.iter_rows(values_only=True)]
            )
        finally:
            workbook.close()


def load_workbook_styled(workspace: Path, path: str, sheet: str | None = None):
    """Load a worksheet with styles and formulas intact.

    Returns ``(workbook, worksheet)``. Unlike :func:`load_grid` this keeps
    ``data_only=False``, which is the only way to see formula text, and avoids
    read-only mode, which strips the style objects the formatting checks need.
    """
    from openpyxl import load_workbook

    with resolve_artifact(workspace, path) as artifact:
        if artifact.suffix.lower() not in EXCEL_SUFFIXES:
            raise SheetError(
                f"formatting checks require an Excel file, got {artifact.suffix!r}"
            )

        with _xlsx_stream(artifact, workspace) as stream:
            workbook = load_workbook(stream, data_only=False, read_only=False)
            return workbook, _pick_sheet(workbook, sheet, artifact.name)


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


@dataclass
class _XlsCacheState:
    """Lock-free run cache state allocating a temp folder on first ``.xls`` miss."""

    entries: dict[tuple[Any, ...], Path] = field(default_factory=dict)
    meta: dict[str, Path] = field(default_factory=dict)
    stacks: list[contextlib.ExitStack] = field(default_factory=list)


_XLS_CACHE: contextvars.ContextVar[_XlsCacheState | None] = contextvars.ContextVar(
    "ge_criteria_xls_cache", default=None
)


@contextlib.contextmanager
def xls_conversion_cache() -> Iterator[None]:
    """Scope a lock-free on-disk ``.xls``-to-``.xlsx`` cache to one run."""
    if _XLS_CACHE.get() is not None:
        yield
        return
    state = _XlsCacheState()
    token = _XLS_CACHE.set(state)
    try:
        yield
    finally:
        _XLS_CACHE.reset(token)
        while state.stacks:
            state.stacks.pop().close()


def _lazy_cache_dir(state: _XlsCacheState) -> Path:
    """Create the shared cache directory lazily without locks on first ``.xls``."""
    existing = state.meta.get("dir")
    if existing is not None:
        return existing
    stack = contextlib.ExitStack()
    candidate = stack.enter_context(private_temp_dir())
    chosen = state.meta.setdefault("dir", candidate)
    if chosen is candidate:
        state.stacks.append(stack)
    else:
        stack.close()
    return chosen


@contextlib.contextmanager
def _translate_companion_refusals(companion_name: str) -> Iterator[None]:
    """Translate companion symlink/type errors into ``RefusedArtifact``."""
    try:
        yield
    except NotRegularFileError as exc:
        raise RefusedArtifact(
            f"agent artifact {companion_name!r} refused: {exc}"
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RefusedArtifact(
                f"agent artifact {companion_name!r} refused: "
                "symbolic links are not allowed"
            ) from exc
        raise


def _open_companion_dir(
    stack: contextlib.ExitStack, workspace: Path, xls_path: Path
) -> tuple[Path, int, Path] | None:
    """Open pinned ``<stem>_files`` under *workspace*, or return ``None`` if absent."""
    companion_dir = xls_path.with_name(f"{xls_path.stem}_files")
    with _translate_companion_refusals(companion_dir.name):
        resolved_root, root_fd = stack.enter_context(open_root_dir(workspace))
        try:
            comp_fd, comp_resolved = stack.enter_context(
                open_directory(
                    companion_dir,
                    root=workspace,
                    root_fd=root_fd,
                    resolved_root=resolved_root,
                )
            )
        except FileNotFoundError:
            return None
        return companion_dir, comp_fd, comp_resolved


def _xls_cache_key(artifact: OpenedArtifact, workspace: Path | None) -> tuple[Any, ...]:
    """Build a cache key covering workbook stats, path, and companion stats."""
    companion_stats: tuple[tuple[Any, ...], ...] = ()
    if workspace is not None:
        with contextlib.ExitStack() as stack:
            opened = _open_companion_dir(stack, workspace, artifact.path)
            if opened is not None:
                _, comp_fd, _ = opened
                entries: list[tuple[Any, ...]] = []
                for name in sorted(os.listdir(comp_fd)):
                    try:
                        st = os.stat(name, dir_fd=comp_fd, follow_symlinks=False)
                        entries.append(
                            (
                                name,
                                st.st_mode,
                                st.st_dev,
                                st.st_ino,
                                st.st_size,
                                st.st_mtime_ns,
                                st.st_ctime_ns,
                            )
                        )
                    except FileNotFoundError:
                        entries.append((name, None))
                companion_stats = tuple(entries)
    return (artifact.stat_key(), str(artifact.path), companion_stats)


def _stage_xls_companions(workspace: Path, xls_path: Path, temp_dir: Path) -> None:
    """Copy one-level verified ``<stem>_files`` regular entries into *temp_dir*."""
    with contextlib.ExitStack() as stack:
        opened = _open_companion_dir(stack, workspace, xls_path)
        if opened is None:
            return
        companion_dir, comp_fd, comp_resolved = opened
        staged_dir = temp_dir / companion_dir.name
        staged_dir.mkdir(mode=0o700)
        with _translate_companion_refusals(companion_dir.name):
            for name in sorted(os.listdir(comp_fd)):
                with open_regular_at(comp_fd, name, comp_resolved) as handle:
                    OpenedArtifact(companion_dir / name, handle).temp_copy(
                        staged_dir, filename=name
                    )


def _convert_xls_to(
    artifact: OpenedArtifact,
    temp_dir: Path,
    destination: Path,
    *,
    workspace: Path | None = None,
) -> Path:
    """Convert *artifact* (and optional ``_files`` dir) inside *temp_dir*."""
    from xls2xlsx import XLS2XLSX

    source = artifact.temp_copy(temp_dir, filename="source.xls")
    if workspace is not None:
        _stage_xls_companions(workspace, artifact.path, temp_dir)
    XLS2XLSX(str(source), dirname=str(temp_dir)).to_xlsx(str(destination))
    return destination


@contextlib.contextmanager
def _xlsx_stream(
    artifact: OpenedArtifact, workspace: Path | None = None
) -> Iterator[BinaryIO]:
    """Yield a readable workbook stream, converting ``.xls`` in a private temp dir."""
    if artifact.suffix.lower() != ".xls":
        yield artifact.stream()
        return

    state = _XLS_CACHE.get()
    if state is None:
        with private_temp_dir() as temp_dir:
            converted = _convert_xls_to(
                artifact, temp_dir, temp_dir / "converted.xlsx", workspace=workspace
            )
            with converted.open("rb") as handle:
                yield handle
        return

    cache_key = _xls_cache_key(artifact, workspace)
    cached = state.entries.get(cache_key)
    if cached is not None:
        cached_handle: BinaryIO | None = None
        try:
            cached_handle = cached.open("rb")
        except FileNotFoundError:
            cached_handle = None
        if cached_handle is not None:
            with cached_handle:
                yield cached_handle
            return

    cache_dir = _lazy_cache_dir(state)
    work_dir = Path(tempfile.mkdtemp(dir=cache_dir, prefix="work-"))
    try:
        staged = _convert_xls_to(
            artifact, work_dir, work_dir / "converted.xlsx", workspace=workspace
        )
        if _xls_cache_key(artifact, workspace) == cache_key:
            slot_digest = hashlib.sha256(repr(cache_key).encode("utf-8")).hexdigest()[
                :24
            ]
            slot = cache_dir / f"{slot_digest}.xlsx"
            os.replace(staged, slot)
            state.entries[cache_key] = slot
            target = slot
        else:
            target = staged
        with target.open("rb") as handle:
            yield handle
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
