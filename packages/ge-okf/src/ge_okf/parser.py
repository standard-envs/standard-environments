"""OKF Frontmatter and Markdown AST Parser."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path

import yaml
from markdown_it import MarkdownIt
from pydantic import ValidationError

from ge_okf.models import (
    InlineLink,
    MarkdownHeading,
    OKFDocument,
    OKFFrontmatter,
    OKFIndexDocument,
    OKFLogDocument,
)

GENERATED_REPORT_NAMES = frozenset(
    {"graph_report.md", "freshness_report.md", "validation_report.md"}
)


class ParserError(Exception):
    """Exception raised during document parsing."""

    def __init__(
        self, message: str, line: int | None = None, file_path: str = ""
    ) -> None:
        super().__init__(message)
        self.message = message
        self.line = line
        self.file_path = file_path


def slugify_heading(text: str) -> str:
    """Generate a normalized GitHub-compatible heading anchor."""
    text = text.strip().lower()
    text = re.sub(r"!\[(.*?)\]\(.*?\)", r"\1", text)
    text = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", text)
    text = re.sub(r"\[(.*?)\]\[.*?\]", r"\1", text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def extract_frontmatter_raw(content: str) -> tuple[str, str, int]:
    """Split Markdown into frontmatter, body, and frontmatter line count."""
    # Strip UTF-8 BOM if present
    if content.startswith("\ufeff"):
        content = content[1:]

    lines = content.splitlines(keepends=True)
    if not lines or not lines[0].strip().startswith("---"):
        raise ParserError(
            "File does not start with frontmatter delimiter '---'", line=1
        )

    closing_index = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            closing_index = i
            break

    if closing_index == -1:
        raise ParserError("Unclosed frontmatter delimiter '---'", line=1)

    raw_frontmatter = "".join(lines[1:closing_index])
    body = "".join(lines[closing_index + 1 :])
    frontmatter_line_count = closing_index + 1

    return raw_frontmatter, body, frontmatter_line_count


def parse_markdown_ast(
    body: str, frontmatter_line_count: int = 0
) -> tuple[list[MarkdownHeading], list[InlineLink]]:
    """Parse markdown body using markdown-it-py to extract headings and links."""
    md = MarkdownIt()
    tokens = md.parse(body)

    headings: list[MarkdownHeading] = []
    inline_links: list[InlineLink] = []

    for i, token in enumerate(tokens):
        # Extract headings
        if token.type == "heading_open":
            level = (
                int(token.tag[1:])
                if len(token.tag) > 1 and token.tag[1:].isdigit()
                else 1
            )
            heading_text = ""
            if i + 1 < len(tokens) and tokens[i + 1].type == "inline":
                heading_text = tokens[i + 1].content.strip()

            line_no = (token.map[0] + frontmatter_line_count + 1) if token.map else 1
            slug = slugify_heading(heading_text)
            headings.append(
                MarkdownHeading(
                    level=level,
                    text=heading_text,
                    slug=slug,
                    line=line_no,
                )
            )

        # Extract inline links
        if token.type == "inline" and token.children:
            # A link's line is its paragraph's first line, by design: graph.jsonl's
            # line_number is generated from this, so a hand edit there is overwritten
            # on the next regeneration (review, PR 526).
            block_line_offset = (
                (token.map[0] + frontmatter_line_count + 1) if token.map else 1
            )
            j = 0
            while j < len(token.children):
                child = token.children[j]
                if child.type == "link_open":
                    href = str(child.attrs.get("href", "")) if child.attrs else ""
                    link_text = ""
                    k = j + 1
                    while (
                        k < len(token.children)
                        and token.children[k].type != "link_close"
                    ):
                        if token.children[k].content:
                            link_text += token.children[k].content
                        k += 1

                    is_external = href.startswith(
                        ("http://", "https://", "mailto:", "ftp://")
                    )
                    target_path: str | None = None
                    target_anchor: str | None = None

                    if not is_external:
                        if "#" in href:
                            parts = href.split("#", 1)
                            target_path = parts[0] if parts[0] else None
                            target_anchor = parts[1] if parts[1] else None
                        else:
                            target_path = href
                            target_anchor = None

                    inline_links.append(
                        InlineLink(
                            text=link_text.strip(),
                            raw_target=href,
                            target_path=target_path,
                            target_anchor=target_anchor,
                            is_external=is_external,
                            line=block_line_offset,
                        )
                    )
                    j = k
                j += 1

    return headings, inline_links


def parse_okf_file(
    file_path: str | Path,
    repo_root: str | Path | None = None,
) -> OKFDocument:
    """Parse a single OKF markdown file into an OKFDocument instance."""
    path_obj = Path(file_path).resolve()
    if not path_obj.is_file():
        raise FileNotFoundError(f"OKF file not found: {file_path}")

    raw_bytes = path_obj.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ParserError(
            f"File is not valid UTF-8: {exc}", line=1, file_path=str(path_obj)
        ) from exc

    line_count = len(content.splitlines())

    root_path = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    try:
        rel_path = path_obj.relative_to(root_path).as_posix()
    except ValueError:
        rel_path = path_obj.as_posix()

    raw_fm, body, fm_lines = extract_frontmatter_raw(content)

    try:
        fm_data = yaml.load(raw_fm, Loader=yaml.SafeLoader) or {}
    except (yaml.YAMLError, ValueError) as e:
        line = getattr(e, "problem_mark", None)
        line_no = line.line + 2 if line else 1
        msg = getattr(e, "problem", str(e))
        raise ParserError(
            f"YAML Syntax Error: {msg}", line=line_no, file_path=rel_path
        ) from e

    if not isinstance(fm_data, dict):
        raise ParserError(
            "Frontmatter must be a YAML mapping/dictionary",
            line=1,
            file_path=rel_path,
        )

    try:
        frontmatter = OKFFrontmatter(**fm_data)
    except ValidationError as exc:
        raise ParserError(
            f"Frontmatter schema validation failed: {exc}",
            line=2,
            file_path=rel_path,
        ) from exc
    headings, inline_links = parse_markdown_ast(body, frontmatter_line_count=fm_lines)

    return OKFDocument(
        path=path_obj,
        relative_path=rel_path,
        frontmatter=frontmatter,
        body=body,
        raw_frontmatter=raw_fm,
        headings=headings,
        inline_links=inline_links,
        line_count=line_count,
        frontmatter_line_count=fm_lines,
        sha256=sha256_hex,
    )


def parse_okf_index_file(
    file_path: str | Path,
    bundle_root: str | Path,
) -> OKFIndexDocument:
    """Parse a reserved index.md, including optional root version metadata."""
    path_obj = Path(file_path).resolve()
    root = Path(bundle_root).resolve()
    try:
        content = path_obj.read_text(encoding="utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as exc:
        raise ParserError(
            f"File is not valid UTF-8: {exc}", line=1, file_path=str(path_obj)
        ) from exc
    body = content
    okf_version: str | None = None

    if content.startswith(("---\n", "---\r\n")):
        raw_fm, body, fm_lines = extract_frontmatter_raw(content)
        try:
            fm_data = yaml.load(raw_fm, Loader=yaml.SafeLoader) or {}
        except (yaml.YAMLError, ValueError) as exc:
            raise ParserError(
                f"YAML Syntax Error: {exc}", line=1, file_path=str(path_obj)
            ) from exc
        if not isinstance(fm_data, dict):
            raise ParserError(
                "Index frontmatter must be a YAML mapping/dictionary",
                line=1,
                file_path=str(path_obj),
            )
        if path_obj.parent == root and fm_data.get("okf_version") is not None:
            okf_version = str(fm_data["okf_version"])
    else:
        fm_lines = 0

    headings, inline_links = parse_markdown_ast(body, frontmatter_line_count=fm_lines)
    return OKFIndexDocument(
        path=path_obj,
        body=body,
        okf_version=okf_version,
        headings=headings,
        inline_links=inline_links,
    )


def parse_okf_log_file(file_path: str | Path) -> OKFLogDocument:
    """Parse a reserved log.md and collect ISO date entry headings."""
    path_obj = Path(file_path).resolve()
    body = path_obj.read_text(encoding="utf-8").removeprefix("\ufeff")
    headings, inline_links = parse_markdown_ast(body)
    entry_dates = [
        heading.text
        for heading in headings
        if heading.level == 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", heading.text)
    ]
    return OKFLogDocument(
        path=path_obj,
        body=body,
        entry_dates=entry_dates,
        headings=headings,
        inline_links=inline_links,
    )


def _parse_index_as_graph_document(
    file_path: Path,
    bundle_root: Path,
    repo_root: str | Path | None,
) -> OKFDocument:
    """Adapt a canonical reserved index to the graph's concept representation."""
    parsed = parse_okf_index_file(file_path, bundle_root=bundle_root)
    raw_bytes = file_path.read_bytes()
    content = raw_bytes.decode("utf-8").removeprefix("\ufeff")
    raw_frontmatter = ""
    frontmatter_line_count = 0
    if content.startswith(("---\n", "---\r\n")):
        raw_frontmatter, _, frontmatter_line_count = extract_frontmatter_raw(content)
        frontmatter_data = yaml.load(raw_frontmatter, Loader=yaml.SafeLoader) or {}
        if file_path.parent != bundle_root or not isinstance(frontmatter_data, dict):
            raise ParserError("Only the bundle-root index.md may have frontmatter")
        if set(frontmatter_data) != {"okf_version"}:
            raise ParserError(
                "Canonical index frontmatter may contain only okf_version"
            )

    root_path = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    try:
        relative_path = file_path.relative_to(root_path).as_posix()
    except ValueError:
        relative_path = file_path.as_posix()
    title = next(
        (heading.text for heading in parsed.headings if heading.text.strip()),
        file_path.parent.name.replace("-", " ").title() or "Index",
    )

    return OKFDocument(
        path=file_path,
        relative_path=relative_path,
        frontmatter=OKFFrontmatter(
            type="Index",
            title=title,
            description=None,
            resource=None,
            timestamp=None,
            generated=None,
            verified=None,
            stale_after=None,
            superseded_by=None,
        ),
        body=parsed.body,
        raw_frontmatter=raw_frontmatter,
        headings=parsed.headings,
        inline_links=parsed.inline_links,
        line_count=len(content.splitlines()),
        frontmatter_line_count=frontmatter_line_count,
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def parse_okf_directory(
    directory: str | Path,
    repo_root: str | Path | None = None,
    recursive: bool = True,
    exclude_names: set[str] | None = None,
    include_generated_reports: bool = False,
    include_index_documents: bool = False,
) -> list[OKFDocument]:
    """Parse concept Markdown, excluding generated reports by default."""
    dir_path = Path(directory).resolve()
    if not dir_path.is_dir():
        return []

    pattern = "**/*.md" if recursive else "*.md"
    documents: list[OKFDocument] = []
    excluded = {name.lower() for name in (exclude_names or set())}
    if not include_generated_reports:
        excluded.update(GENERATED_REPORT_NAMES)
    for md_file in sorted(dir_path.glob(pattern)):
        reserved = {"log.md"}
        if not include_index_documents:
            reserved.add("index.md")
        if md_file.name.lower() in reserved | excluded:
            continue
        try:
            try:
                doc = parse_okf_file(md_file, repo_root=repo_root)
            except ParserError:
                if md_file.name.lower() != "index.md":
                    raise
                doc = _parse_index_as_graph_document(md_file, dir_path, repo_root)
            documents.append(doc)
        except (OSError, ParserError, ValidationError) as exc:
            raise ParserError(
                f"Failed to parse '{md_file.as_posix()}': {exc}",
                file_path=md_file.as_posix(),
            ) from exc

    return documents


class OKFParser:
    """High-level OKF Parser utility class."""

    def __init__(self, workspace_root: str | Path = ".") -> None:
        self.workspace_root = Path(workspace_root).resolve()

    def parse_file(self, file_path: str | Path) -> OKFDocument:
        """Parse a single OKF document."""
        return parse_okf_file(file_path, repo_root=self.workspace_root)

    def parse_directory(
        self,
        directory: str | Path,
        recursive: bool = True,
        exclude_names: set[str] | None = None,
        include_generated_reports: bool = False,
        include_index_documents: bool = False,
    ) -> list[OKFDocument]:
        """Parse all OKF documents in a directory."""
        return parse_okf_directory(
            directory,
            repo_root=self.workspace_root,
            recursive=recursive,
            exclude_names=exclude_names,
            include_generated_reports=include_generated_reports,
            include_index_documents=include_index_documents,
        )
