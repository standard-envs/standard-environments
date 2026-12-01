"""Document criteria for docx, pptx, and pdf.

The legacy suite had one verifier per format per concern
(``jupiter_pptx_content``, ``jupiter_pptx_formatting``, ``page_count_check``,
``content_length_check``), which meant the same "does this text appear"
question was implemented three times with three different notions of what
counts as the document's text.

Here extraction is one dispatcher keyed on suffix, and the criteria are written
against extracted text. Adding a format means adding an extractor, not a new
family of criteria -- which is the point, because the format a task hands back
is not knowable in advance.

Units are addressed by ``part``: a page for PDF, a slide for PPTX, a paragraph
for DOCX. ``part=None`` means the whole document.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from rewardkit import criterion

from ._compare import compare
from ._evidence import OpenedArtifact
from ._missing import missing_artifact_fails
from ._sheets import Resolver, resolve_artifact, resolve_reference


class DocumentError(ValueError):
    """Raised when a document cannot be read or a part does not exist."""


def _extract_parts(artifact: OpenedArtifact) -> list[str]:
    """Return the document's text split into its natural units.

    The unit differs by format on purpose -- a PDF page and a PPTX slide are
    both "the thing a human points at" -- and joining them recovers the whole
    document, so callers never need to know which is which.
    """
    suffix = artifact.suffix.lower()

    if suffix == ".docx":
        return _extract_docx(artifact)
    if suffix == ".pptx":
        return _extract_pptx(artifact)
    if suffix == ".pdf":
        return _extract_pdf(artifact)
    if suffix in {".txt", ".md"}:
        with io.TextIOWrapper(
            artifact.stream(), encoding="utf-8", errors="replace", newline=None
        ) as text:
            return [line.rstrip("\n") for line in text]

    raise DocumentError(
        f"unsupported document type {suffix!r}; "
        "expected .docx, .pptx, .pdf, .txt, or .md"
    )


def _extract_docx(artifact: OpenedArtifact) -> list[str]:
    """Paragraphs, including text inside tables.

    Table text is included because a docx table cell is a paragraph container
    and a reader would count its contents as part of the document. Cell-level
    assertions still go through :func:`docx_table_cell_matches`.
    """
    from docx import Document

    document = Document(artifact.stream())
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return parts


def _extract_pptx(artifact: OpenedArtifact) -> list[str]:
    """One entry per slide, joining every shape that carries text."""
    from pptx import Presentation

    slides = []
    for slide in Presentation(artifact.stream()).slides:
        chunks = [
            shape.text_frame.text for shape in slide.shapes if shape.has_text_frame
        ]
        slides.append("\n".join(chunks))
    return slides


def _extract_pdf(artifact: OpenedArtifact) -> list[str]:
    """One entry per page of extracted text.

    Scanned PDFs with no text layer yield empty strings rather than an error;
    that is a real and detectable outcome (``op="is_empty"``), and OCR is out
    of scope for a deterministic grader.
    """
    from pypdf import PdfReader

    return [(page.extract_text() or "") for page in PdfReader(artifact.stream()).pages]


def _text_of(
    workspace: Path,
    path: str,
    part: int | None,
    resolver: Resolver | None = None,
) -> str:
    """Text of *path*, found by *resolver* (the agent's output by default)."""
    resolve = resolve_artifact if resolver is None else resolver
    with resolve(workspace, path) as artifact:
        parts = _extract_parts(artifact)
    if part is None:
        return "\n".join(parts)
    if not 0 <= part < len(parts):
        raise DocumentError(
            f"{path} has {len(parts)} part(s); index {part} is out of range"
        )
    return parts[part]


@criterion(
    description="{path} text {op} expected={expected} min={minimum} max={maximum}",
    shared=True,
)
@missing_artifact_fails
def document_text_matches(
    workspace: Path,
    path: str,
    op: str = "contains",
    expected: Any = None,
    minimum: float | None = None,
    maximum: float | None = None,
    part: int | None = None,
    case_sensitive: bool = False,
) -> bool:
    """Check the text of a docx, pptx, pdf, txt, or md file.

    Args:
        path: File inside the workspace; may be a glob.
        op: Any operator from ``ge_criteria._compare``: ``contains``,
            ``not_contains``, ``regex``, ``exact_match``, ``is_empty``,
            ``not_empty``, or the numeric ones when the text is a number.
        minimum: Lower bound for ``greater_than`` and ``between``.
        maximum: Upper bound for ``less_than`` and ``between``.
        part: Zero-based index of a page (pdf), slide (pptx), or paragraph
            (docx). ``None`` checks the whole document.
        case_sensitive: Whether text comparison respects case.
    """
    return compare(
        _text_of(workspace, path, part),
        op,
        expected=expected,
        minimum=minimum,
        maximum=maximum,
        case_sensitive=case_sensitive,
    )


@criterion(description="{path} has {op} {expected} part(s)", shared=True)
@missing_artifact_fails
def document_part_count(
    workspace: Path,
    path: str,
    expected: int,
    op: str = "equals_number",
) -> bool:
    """Check the page count (pdf), slide count (pptx), or paragraph count (docx).

    Args:
        op: ``equals_number``, ``greater_than``, or ``less_than``. The bound
            for the inequalities is taken from *expected*.
    """
    with resolve_artifact(workspace, path) as artifact:
        count = len(_extract_parts(artifact))
    return compare(
        count,
        op,
        expected=expected,
        minimum=float(expected),
        maximum=float(expected),
    )


@criterion(description="{path} table {table}[{row},{col}] {op} {expected}", shared=True)
@missing_artifact_fails
def docx_table_cell_matches(
    workspace: Path,
    path: str,
    row: int,
    col: int,
    op: str = "exact_match",
    expected: Any = None,
    minimum: float | None = None,
    maximum: float | None = None,
    table: int = 0,
    case_sensitive: bool = False,
) -> bool:
    """Check one cell of a table in a .docx file.

    Args:
        row: Zero-based row index, counting the header row as row 0.
        col: Zero-based column index.
        minimum: Lower bound for ``greater_than`` and ``between``.
        maximum: Upper bound for ``less_than`` and ``between``.
        table: Zero-based index of the table within the document.
    """
    from docx import Document

    with resolve_artifact(workspace, path) as artifact:
        document = Document(artifact.stream())

    if not 0 <= table < len(document.tables):
        raise DocumentError(
            f"{path} has {len(document.tables)} table(s); index {table} is out of range"
        )
    rows = document.tables[table].rows
    if not 0 <= row < len(rows):
        raise DocumentError(
            f"{path} table {table} has {len(rows)} row(s); index {row} is out of range"
        )
    cells = rows[row].cells
    if not 0 <= col < len(cells):
        raise DocumentError(
            f"{path} table {table} row {row} has {len(cells)} cell(s); "
            f"index {col} is out of range"
        )

    return compare(
        cells[col].text,
        op,
        expected=expected,
        minimum=minimum,
        maximum=maximum,
        case_sensitive=case_sensitive,
    )


@criterion(
    description="{path} text similarity to {expected_path} >= {threshold}", shared=True
)
@missing_artifact_fails
def document_text_similarity(
    workspace: Path,
    path: str,
    expected_path: str,
    threshold: float = 0.0,
) -> float:
    """Score text similarity between two documents, across formats.

    Returns the ratio directly (0.0-1.0) so it reads as partial credit rather
    than pass/fail. Comparing a generated .docx against a reference .pdf is
    legitimate here -- both reduce to text first.

    Args:
        threshold: When above 0, the ratio is floored to 0.0 if it does not
            reach the threshold, turning the criterion into a graded gate.
    """
    from difflib import SequenceMatcher

    actual = _text_of(workspace, path, None)
    expected = _text_of(workspace, expected_path, None, resolve_reference)

    ratio = SequenceMatcher(None, actual.split(), expected.split()).ratio()
    return ratio if ratio >= threshold else 0.0


__all__ = [
    "document_part_count",
    "document_text_matches",
    "document_text_similarity",
    "docx_table_cell_matches",
]
