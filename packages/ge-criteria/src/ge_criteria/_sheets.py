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

import builtins
import contextlib
import contextvars
import csv
import email
import errno
import hashlib
import io
import os
import re
import shutil
import stat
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
    open_subdirectory_at,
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
            # Pin workspace fd across verification and downstream companion staging.
            pinned_fd = os.dup(root_fd)
            try:
                handle = open_regular(
                    target, root=workspace, root_fd=root_fd, resolved_root=resolved_root
                )
            except BaseException:
                os.close(pinned_fd)
                raise
            return OpenedArtifact(
                target, handle, root_fd=pinned_fd, resolved_root=resolved_root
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
    stack: contextlib.ExitStack,
    workspace: Path,
    xls_path: Path,
    *,
    artifact: OpenedArtifact | None = None,
) -> tuple[Path, int, Path, Path, int] | None:
    """Open pinned ``<stem>_files`` under the workbook root, or ``None`` if absent."""
    companion_dir = xls_path.with_name(f"{xls_path.stem}_files")
    with _translate_companion_refusals(companion_dir.name):
        if artifact is not None and artifact.root_fd is not None:
            root_fd = artifact.root_fd
            resolved_root = (
                artifact.resolved_root
                if artifact.resolved_root is not None
                else workspace.resolve(strict=False)
            )
        else:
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
        return companion_dir, comp_fd, comp_resolved, resolved_root, root_fd


def _iter_companion_entries(
    cur_dir: Path,
    cur_fd: int,
    cur_resolved: Path,
    rel_dir: Path = Path(),
    *,
    allow_missing: bool = False,
) -> Iterator[tuple[Path, Path, int, Path, str, os.stat_result | None]]:
    """Yield *cur_fd* entries, refusing symlinks (callers still use
    ``open_regular_at``; *allow_missing* yields ``stat=None``)."""
    dir_stack: list[tuple[Any, Path, Path, int, Path, Iterator[str]]] = [
        (None, rel_dir, cur_dir, cur_fd, cur_resolved, iter(sorted(os.listdir(cur_fd))))
    ]
    try:
        while dir_stack:
            ctx, cur_rel, dir_path, dir_fd, dir_resolved, names_iter = dir_stack[-1]
            try:
                name = next(names_iter)
            except StopIteration:
                dir_stack.pop()
                if ctx is not None:
                    ctx.__exit__(None, None, None)
                continue
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                if not allow_missing:
                    raise
                yield (cur_rel, dir_path, dir_fd, dir_resolved, name, None)
                continue
            if stat.S_ISLNK(st.st_mode):
                raise RefusedArtifact(
                    f"agent artifact {dir_path.name!r} refused: "
                    "symbolic links are not allowed"
                )
            yield (cur_rel, dir_path, dir_fd, dir_resolved, name, st)
            if stat.S_ISDIR(st.st_mode):
                try:
                    sub_ctx = open_subdirectory_at(dir_fd, name, dir_resolved)
                    sub_fd, sub_resolved = sub_ctx.__enter__()
                except FileNotFoundError:
                    if not allow_missing:
                        raise
                    continue
                try:
                    sub_names = iter(sorted(os.listdir(sub_fd)))
                except BaseException:
                    sub_ctx.__exit__(None, None, None)
                    raise
                dir_stack.append(
                    (
                        sub_ctx,
                        cur_rel / name,
                        dir_path / name,
                        sub_fd,
                        sub_resolved,
                        sub_names,
                    )
                )
    finally:
        while dir_stack:
            ctx = dir_stack.pop()[0]
            if ctx is not None:
                ctx.__exit__(None, None, None)


def _xls_cache_key(artifact: OpenedArtifact, workspace: Path | None) -> tuple[Any, ...]:
    """Build a cache key covering workbook, pinned root inode, and companion stats."""
    root_id: tuple[int, int] | None = None
    if artifact.root_fd is not None:
        root_st = os.fstat(artifact.root_fd)
        root_id = (root_st.st_dev, root_st.st_ino)
    companion_stats: tuple[tuple[Any, ...], ...] = ()
    if workspace is not None:
        with contextlib.ExitStack() as stack:
            opened = _open_companion_dir(
                stack, workspace, artifact.path, artifact=artifact
            )
            if opened is not None:
                companion_dir, comp_fd, comp_resolved, _resolved_root, root_fd = opened
                if root_id is None:
                    root_st = os.fstat(root_fd)
                    root_id = (root_st.st_dev, root_st.st_ino)
                entries: list[tuple[Any, ...]] = []
                with _translate_companion_refusals(companion_dir.name):
                    for rel_dir, _, _, _, name, st in _iter_companion_entries(
                        companion_dir,
                        comp_fd,
                        comp_resolved,
                        allow_missing=True,
                    ):
                        rel_key = (rel_dir / name).as_posix()
                        if st is None:
                            entries.append((rel_key, None))
                        else:
                            entries.append(
                                (
                                    rel_key,
                                    st.st_mode,
                                    st.st_dev,
                                    st.st_ino,
                                    st.st_size,
                                    st.st_mtime_ns,
                                    st.st_ctime_ns,
                                )
                            )
                companion_stats = tuple(entries)
    # Review (_xls_cache_key), shown invalid: Harbor calls ge_criteria.verifier.run on
    # a finished workspace with no concurrent writer under xls_conversion_cache(), so
    # create+delete of <stem>_files across key checks cannot occur in grading.
    return (artifact.stat_key(), str(artifact.path), root_id, companion_stats)


def _stage_xls_companions(
    workspace: Path,
    xls_path: Path,
    temp_dir: Path,
    *,
    artifact: OpenedArtifact | None = None,
) -> None:
    """Copy verified ``<stem>_files`` regular entries and subdirs into *temp_dir*."""
    with contextlib.ExitStack() as stack:
        opened = _open_companion_dir(stack, workspace, xls_path, artifact=artifact)
        if opened is None:
            return
        companion_dir, comp_fd, comp_resolved, _resolved_root, _root_fd = opened
        staged_dir = temp_dir / companion_dir.name
        staged_dir.mkdir(mode=0o700)
        with _translate_companion_refusals(companion_dir.name):
            for (
                rel_dir,
                cur_dir,
                cur_fd,
                cur_resolved,
                name,
                st,
            ) in _iter_companion_entries(companion_dir, comp_fd, comp_resolved):
                if st is not None and stat.S_ISDIR(st.st_mode):
                    (staged_dir / rel_dir / name).mkdir(mode=0o700)
                else:
                    with open_regular_at(cur_fd, name, cur_resolved) as handle:
                        OpenedArtifact(cur_dir / name, handle).temp_copy(
                            staged_dir / rel_dir, filename=name
                        )


_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_TEXT_PREFLIGHT_SUFFIXES = frozenset(
    {".xls", ".htm", ".html", ".xhtml", ".xml", ".css", ".mht", ".mhtml", ".txt", ""}
)
_CSS_REF_RE = re.compile(
    r"@import\s+(?:url\(\s*['\"]?([^'\")\s;]+)|['\"]([^'\";]+)['\"])"
    r"|url\(\s*['\"]?([^'\")\s]+)",
    re.IGNORECASE,
)


@dataclass
class _ActiveXlsState:
    """Per-conversion offline guard root and active CSS ``@import`` stack."""

    root: Path
    active_css_uris: set[str] = field(default_factory=set)
    refused: RefusedArtifact | None = None

    def refuse(self, error: RefusedArtifact) -> RefusedArtifact:
        """Retain the first refusal across ``xls2xlsx`` exception wrappers."""
        if self.refused is None:
            self.refused = error
        return error


_ACTIVE_XLS_STATE: contextvars.ContextVar[_ActiveXlsState | None] = (
    contextvars.ContextVar("ge_criteria_active_xls_state", default=None)
)


@contextlib.contextmanager
def _active_xls_conversion(temp_root: Path) -> Iterator[_ActiveXlsState]:
    """Bind per-conversion offline guard and CSS ``@import`` cycle tracking."""
    state = _ActiveXlsState(temp_root)
    token = _ACTIVE_XLS_STATE.set(state)
    try:
        yield state
    finally:
        _ACTIVE_XLS_STATE.reset(token)


def _check_css_refs(css_text: str, base_dir: Path, temp_root: Path, label: str) -> None:
    """Validate CSS ``@import`` and ``url(...)`` targets stay inside *temp_root*."""
    for match in _CSS_REF_RE.finditer(css_text):
        ref = match.group(1) or match.group(2) or match.group(3)
        if ref:
            _check_staged_ref(ref, base_dir, temp_root, label)


def _check_staged_ref(
    ref: str, base_dir: Path, temp_root: Path, label: str
) -> Path | None:
    """Validate an HTML/CSS *ref* stays local to *temp_root* without URL schemes."""
    candidate = ref.strip()
    if (
        not candidate
        or candidate.startswith("#")
        or candidate.lower().startswith("data:")
    ):
        return None
    if "://" in candidate or candidate.startswith("//") or candidate.startswith("\\"):
        raise RefusedArtifact(
            f"agent artifact {label!r} refused: "
            "external spreadsheet resource references are not allowed"
        )
    resolved = (base_dir / candidate).resolve(strict=False)
    if not resolved.is_relative_to(temp_root):
        raise RefusedArtifact(
            f"agent artifact {label!r} refused: "
            "spreadsheet resource path escapes workspace"
        )
    return resolved


def _validate_html_resources(
    html_text: str, base_dir: Path, temp_root: Path, label: str
) -> list[Path]:
    """Validate HTML tags, ``<style>`` blocks, and ``style`` attributes."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "html.parser")
    frame_targets: list[Path] = []
    for tag in soup.find_all(["frame", "link", "img"]):
        attr = "href" if tag.name == "link" else "src"
        value = tag.get(attr)
        if not isinstance(value, str):
            continue
        target = _check_staged_ref(value, base_dir, temp_root, label)
        if tag.name == "frame" and target is not None:
            frame_targets.append(target)
    for style_tag in soup.find_all("style"):
        _check_css_refs(style_tag.get_text(), base_dir, temp_root, label)
    for styled_tag in soup.find_all(style=True):
        inline_css = styled_tag.get("style")
        if isinstance(inline_css, str):
            _check_css_refs(inline_css, base_dir, temp_root, label)
    return frame_targets


def _validate_tabstrip_anchors(
    tab_html: str, tab_dir: Path, temp_root: Path, label: str
) -> None:
    """Validate worksheet links on frame-referenced tabstrip HTML."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(tab_html, "html.parser")
    for anchor in soup.find_all("a"):
        href = anchor.get("href")
        if isinstance(href, str):
            _check_staged_ref(href, tab_dir, temp_root, label)


def _validate_mht_payload(
    raw: bytes, base_dir: Path, temp_root: Path, label: str
) -> None:
    """Validate MHT MIME part destinations and payloads stay inside *temp_root*."""
    from bs4 import UnicodeDammit

    msg = (
        email.message_from_bytes(raw)
        if raw.lstrip().startswith(b"MIME-Version:")
        else email.message_from_string(
            UnicodeDammit(raw, is_html=False).unicode_markup or ""
        )
    )
    html_parts: list[tuple[Path, Path, str]] = []
    frame_targets: set[Path] = set()
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        location = part.get_filename() or part.get("Content-Location") or ""
        if "://" in location and not location.lower().startswith("file://"):
            raise RefusedArtifact(
                f"agent artifact {label!r} refused: "
                "external MHT Content-Location is not allowed"
            )
        # Mirror xls2xlsx.htmlxls2xlsx path rewriting without stripping leading slashes.
        cleaned = re.sub(r"/[C-Z]:/", "./", location.replace("file://", "")).replace(
            ":", ""
        )
        if cleaned and (
            os.path.isabs(cleaned)
            or "\\" in cleaned
            or ".." in Path(cleaned).parts
            or not (base_dir / cleaned).resolve(strict=False).is_relative_to(temp_root)
        ):
            raise RefusedArtifact(
                f"agent artifact {label!r} refused: "
                "MHT part path escapes conversion directory"
            )
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes) and payload:
            part_path = (base_dir / cleaned).resolve(strict=False)
            part_dir = part_path.parent if cleaned else base_dir
            if part.get_content_type() == "text/css" or cleaned.lower().endswith(
                ".css"
            ):
                css_text = UnicodeDammit(payload, is_html=False).unicode_markup or ""
                _check_css_refs(css_text, part_dir, temp_root, label)
            else:
                html_part = UnicodeDammit(payload, is_html=True).unicode_markup or ""
                if html_part.lstrip().startswith("MIME-Version:"):
                    raise RefusedArtifact(
                        f"agent artifact {label!r} refused: "
                        "nested MHT payloads are not allowed"
                    )
                html_parts.append((part_path, part_dir, html_part))
                frame_targets.update(
                    _validate_html_resources(html_part, part_dir, temp_root, label)
                )
    for part_path, part_dir, html_part in html_parts:
        if part_path in frame_targets:
            _validate_tabstrip_anchors(html_part, part_dir, temp_root, label)


def _should_inspect_staged_file(file_path: Path, is_source: bool) -> bool:
    """Peek a staged file header and skip obvious binary assets cleanly."""
    from bs4 import UnicodeDammit

    with file_path.open("rb") as handle:
        head = handle.read(64)
    if is_source and head.startswith(_OLE2_MAGIC):
        return False
    if not is_source and file_path.suffix.lower() not in _TEXT_PREFLIGHT_SUFFIXES:
        trimmed = head.lstrip()
        if trimmed.startswith((b"MIME-Version:", b"<", b"@import")):
            return True
        decoded_head = (
            UnicodeDammit(head, is_html=False).unicode_markup or ""
        ).lstrip()
        if not decoded_head.startswith(("MIME-Version:", "<", "@import")):
            return False
    return True


def _validate_staged_xls_tree(
    temp_dir: Path, source: Path, destination: Path, label: str
) -> None:
    """Reject MHT traversal/companions and SSRF/path-escape URLs before conversion."""
    from bs4 import UnicodeDammit

    temp_root = temp_dir.resolve()
    frame_targets: set[Path] = set()
    html_files: set[Path] = set()
    for file_path in sorted(temp_dir.rglob("*")):
        if not file_path.is_file() or file_path == destination:
            continue
        is_source = file_path == source
        if not _should_inspect_staged_file(file_path, is_source):
            continue
        raw = file_path.read_bytes()
        is_css = file_path.suffix.lower() == ".css"
        decoded = (
            UnicodeDammit(
                raw,
                is_html=not is_css and not raw.lstrip().startswith(b"MIME-Version:"),
            ).unicode_markup
            or ""
        )
        is_mht = (
            file_path.suffix.lower() in {".mht", ".mhtml"}
            or raw.lstrip().startswith(b"MIME-Version:")
            or decoded.lstrip().startswith("MIME-Version:")
        )
        if is_mht:
            if not is_source:
                raise RefusedArtifact(
                    f"agent artifact {label!r} refused: MHT companions are not allowed"
                )
            _validate_mht_payload(raw, file_path.parent.resolve(), temp_root, label)
            continue
        base_dir = file_path.parent.resolve()
        if is_css:
            _check_css_refs(decoded, base_dir, temp_root, label)
            continue
        resolved_file = file_path.resolve()
        html_files.add(resolved_file)
        frame_targets.update(
            _validate_html_resources(decoded, base_dir, temp_root, label)
        )
    for target in sorted(frame_targets & html_files):
        tab_html = UnicodeDammit(target.read_bytes(), is_html=True).unicode_markup or ""
        _validate_tabstrip_anchors(tab_html, target.parent.resolve(), temp_root, label)


def _offline_xls2xlsx_factory():
    """Return ``XLS2XLSX`` hardened against network fetches in conversion."""
    import urllib.parse

    import cssutils
    import xls2xlsx.htmlxls2xlsx as htmlxls2xlsx_mod
    import xls2xlsx.xls2xlsx as xls2xlsx_mod

    if not getattr(htmlxls2xlsx_mod, "_ge_offline_hardened", False):
        orig_css_read = htmlxls2xlsx_mod.CSSStyle.read
        orig_xls_read = xls2xlsx_mod.XLS2XLSX.read
        css_sheet_cls = cssutils.css.cssstylesheet.CSSStyleSheet
        orig_set_css_text = css_sheet_cls._setCssTextWithEncodingOverride

        def _track_css_import_stack(sheet_self: Any, *args: Any, **kwargs: Any):
            """Push active ``@import`` URI while parsing a staged stylesheet."""
            state = _ACTIVE_XLS_STATE.get()
            sheet_uri: str | None = None
            raw_href = getattr(sheet_self, "_href", None)
            if state is not None and isinstance(raw_href, str):
                parsed_href = urllib.parse.urlparse(raw_href)
                if parsed_href.scheme.lower() == "file" and not parsed_href.netloc:
                    candidate = Path(urllib.parse.unquote(parsed_href.path)).resolve(
                        strict=False
                    )
                    if candidate.is_file():
                        sheet_uri = candidate.as_uri()
            if state is None or sheet_uri is None or sheet_uri in state.active_css_uris:
                return orig_set_css_text(sheet_self, *args, **kwargs)
            state.active_css_uris.add(sheet_uri)
            try:
                return orig_set_css_text(sheet_self, *args, **kwargs)
            finally:
                state.active_css_uris.discard(sheet_uri)

        def _guard_target(target: Any) -> Path | None:
            """Refuse URL schemes and out-of-temp-dir local reads during conversion."""
            state = _ACTIVE_XLS_STATE.get()
            if state is None or not isinstance(target, str):
                return None
            try:
                return _check_staged_ref(target, state.root, state.root, "xls")
            except RefusedArtifact as err:
                raise state.refuse(err) from err

        def _offline_css_read(
            f: Any, mode: str = "", quiet: bool = False, retries: int = 3
        ):
            """Wrap ``CSSStyle.read`` to block URL fetches and root escapes."""
            _guard_target(f)
            return orig_css_read(f, mode=mode, quiet=quiet, retries=retries)

        def _offline_xls_read(f: Any):
            """Wrap ``XLS2XLSX.read`` to block URL fetches and root escapes."""
            _guard_target(f)
            return orig_xls_read(f)

        class _OfflineCSSUtils:
            """Isolate ``xls2xlsx`` CSS parsing from default urllib fetching."""

            log = cssutils.log

            @staticmethod
            def parseStyle(cssText: Any, validate: bool | None = None):
                """Forward inline CSS parsing cleanly without network fetches."""
                return cssutils.parseStyle(cssText, validate=validate)

            @staticmethod
            def parseString(cssText: Any, validate: bool = True):
                """Parse CSS cleanly with local-only ``@import`` resolution."""
                state = _ACTIVE_XLS_STATE.get()
                if state is None:
                    return cssutils.parseString(cssText, validate=validate)

                blocked: list[RefusedArtifact] = []

                def _local_fetch(url: str):
                    """Resolve acyclic staged ``@import`` files under active dir."""
                    from bs4 import UnicodeDammit

                    parsed = urllib.parse.urlparse(url)
                    resolved: Path | None
                    if parsed.scheme:
                        if parsed.scheme.lower() != "file" or parsed.netloc:
                            ext_err = state.refuse(
                                RefusedArtifact(
                                    "agent artifact 'xls' refused: "
                                    "external CSS @import fetches are not allowed"
                                )
                            )
                            blocked.append(ext_err)
                            raise ext_err
                        resolved = Path(urllib.parse.unquote(parsed.path)).resolve(
                            strict=False
                        )
                    else:
                        try:
                            resolved = _guard_target(url)
                        except RefusedArtifact as err:
                            blocked.append(state.refuse(err))
                            raise
                        if resolved is None:
                            return ("utf-8", "")
                    if not resolved.is_relative_to(state.root):
                        esc_err = state.refuse(
                            RefusedArtifact(
                                "agent artifact 'xls' refused: "
                                "CSS @import path escapes conversion directory"
                            )
                        )
                        blocked.append(esc_err)
                        raise esc_err
                    if not resolved.is_file():
                        return ("utf-8", "")
                    resolved_uri = resolved.as_uri()
                    if resolved_uri in state.active_css_uris:
                        cyc_err = state.refuse(
                            RefusedArtifact(
                                "agent artifact 'xls' refused: "
                                "cyclic CSS @import is not allowed"
                            )
                        )
                        blocked.append(cyc_err)
                        raise cyc_err
                    css_body = (
                        UnicodeDammit(
                            resolved.read_bytes(), is_html=False
                        ).unicode_markup
                        or ""
                    )
                    return ("utf-8", css_body)

                parser = cssutils.CSSParser(fetcher=_local_fetch, validate=validate)
                sheet = parser.parseString(cssText, href=f"{state.root.as_uri()}/")
                if blocked:
                    raise blocked[0]
                return sheet

        def _guard_write_dest(dest: Any) -> Path:
            """Return canonical write target after verifying staging confinement."""
            resolved = Path(os.fsdecode(dest)).resolve(strict=False)
            state = _ACTIVE_XLS_STATE.get()
            if state is None:
                return resolved
            if not resolved.is_relative_to(state.root):
                raise state.refuse(
                    RefusedArtifact(
                        "agent artifact 'xls' refused: "
                        "MHT part path escapes conversion directory"
                    )
                )
            return resolved

        class _OfflineOS:
            """Confine ``htmlxls2xlsx`` folder creation to the active temp root."""

            def __getattr__(self, name: str) -> Any:
                """Delegate unchanged ``os`` attributes to the stdlib module."""
                return getattr(os, name)

            @staticmethod
            def makedirs(name: Any, mode: int = 0o777, exist_ok: bool = False) -> None:
                """Refuse ``os.makedirs`` calls targeting paths outside staging root."""
                safe_name = _guard_write_dest(name)
                return os.makedirs(safe_name, mode=mode, exist_ok=exist_ok)

        def _offline_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any):
            """Confine ``htmlxls2xlsx`` file writes to the active staging root."""
            target: Any = file
            if (
                isinstance(mode, str)
                and any(flag in mode for flag in ("w", "a", "x", "+"))
                and not isinstance(file, int)
            ):
                target = _guard_write_dest(file)
            return builtins.open(target, mode, *args, **kwargs)

        css_sheet_cls._setCssTextWithEncodingOverride = _track_css_import_stack
        htmlxls2xlsx_mod.CSSStyle.read = staticmethod(_offline_css_read)
        xls2xlsx_mod.XLS2XLSX.read = staticmethod(_offline_xls_read)
        htmlxls2xlsx_mod.cssutils = _OfflineCSSUtils
        htmlxls2xlsx_mod.os = _OfflineOS()
        htmlxls2xlsx_mod.open = _offline_open
        htmlxls2xlsx_mod._ge_offline_hardened = True

    raw_mod_file = getattr(htmlxls2xlsx_mod, "__file__", None)
    if (
        _ACTIVE_XLS_STATE.get() is None
        and isinstance(raw_mod_file, str)
        and not Path(raw_mod_file).with_name("fontnames.yaml").is_file()
    ):
        # Warm fontnames.yaml before _active_xls_conversion locks writes to temp root.
        # Tolerate read-only site-packages so native BIFF .xls still converts cleanly.
        with contextlib.suppress(OSError):
            htmlxls2xlsx_mod.FontUtils()

    return xls2xlsx_mod.XLS2XLSX


def _convert_xls_to(
    artifact: OpenedArtifact,
    temp_dir: Path,
    destination: Path,
    *,
    workspace: Path | None = None,
) -> Path:
    """Convert *artifact* (and optional ``_files`` dir) inside *temp_dir*."""
    XLS2XLSX = _offline_xls2xlsx_factory()

    source = artifact.temp_copy(temp_dir, filename="source.xls")
    if workspace is not None:
        _stage_xls_companions(workspace, artifact.path, temp_dir, artifact=artifact)
    _validate_staged_xls_tree(temp_dir, source, destination, artifact.name)
    with _active_xls_conversion(temp_dir.resolve()) as state:
        XLS2XLSX(str(source), dirname=str(temp_dir)).to_xlsx(str(destination))
        if state.refused is not None:
            raise state.refused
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

    # Review (xls_conversion_cache), shown invalid: Dave's no-locks rule forbids any new
    # lock or single-flight (STA-166 item 13); concurrent cold misses convert in private
    # work dirs and publish via atomic os.replace (duplicate converts are accepted).
    cache_dir = _lazy_cache_dir(state)
    work_dir = Path(tempfile.mkdtemp(dir=cache_dir, prefix="work-"))
    try:
        staged = _convert_xls_to(
            artifact, work_dir, work_dir / "converted.xlsx", workspace=workspace
        )
        if _xls_cache_key(artifact, workspace) == cache_key:
            # Slot path uses a SHA-256 digest of cache_key, never agent filenames.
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
