"""Unit tests for OKF frontmatter and Markdown AST parser."""

from pathlib import Path

import pytest

from ge_okf.parser import (
    OKFParser,
    ParserError,
    extract_frontmatter_raw,
    parse_markdown_ast,
    parse_okf_directory,
    parse_okf_file,
    parse_okf_index_file,
    parse_okf_log_file,
    slugify_heading,
)


def test_parse_directory_reports_invalid_document(temp_okf_workspace: Path):
    broken = temp_okf_workspace / "architectures" / "broken.md"
    broken.write_text("# Missing frontmatter\n", encoding="utf-8")

    with pytest.raises(ParserError, match="broken.md"):
        parse_okf_directory(temp_okf_workspace)


def test_parse_file_rejects_unparseable_dates(temp_okf_workspace: Path):
    broken = temp_okf_workspace / "architectures" / "broken-date.md"
    broken.write_text(
        "---\n"
        "type: architecture\n"
        "title: Broken Date\n"
        "description: The date must be machine-readable.\n"
        "stale_after: next tuesday\n"
        "---\n"
        "# Broken Date\n",
        encoding="utf-8",
    )

    with pytest.raises(ParserError, match="stale_after"):
        parse_okf_file(broken)


def test_extract_frontmatter_raw_clean():
    content = (
        "---\n"
        "type: concept\n"
        "title: My Title\n"
        "description: My Desc\n"
        "---\n\n"
        "# My Title\n\n"
        "Body content."
    )
    raw_fm, body, fm_lines = extract_frontmatter_raw(content)
    assert "type: concept" in raw_fm
    assert "# My Title" in body
    assert fm_lines == 5


def test_extract_frontmatter_utf8_bom():
    content = (
        "\ufeff---\ntype: concept\ntitle: BOM Title\ndescription: Desc\n---\n\nBody."
    )
    raw_fm, body, _ = extract_frontmatter_raw(content)
    assert "type: concept" in raw_fm
    assert "Body." in body


def test_extract_frontmatter_crlf():
    content = (
        "---\r\n"
        "type: concept\r\n"
        "title: CRLF Title\r\n"
        "description: Desc\r\n"
        "---\r\n\r\n"
        "Body."
    )
    raw_fm, body, _ = extract_frontmatter_raw(content)
    assert "type: concept" in raw_fm
    assert "Body." in body


def test_extract_frontmatter_missing_delimiter():
    content = "# No Frontmatter\nJust body content."
    with pytest.raises(ParserError) as exc_info:
        extract_frontmatter_raw(content)
    assert "File does not start with frontmatter delimiter" in str(exc_info.value)


def test_extract_frontmatter_unclosed_delimiter():
    content = "---\ntype: concept\ntitle: Open Frontmatter\n# Missing closing"
    with pytest.raises(ParserError) as exc_info:
        extract_frontmatter_raw(content)
    assert "Unclosed frontmatter delimiter" in str(exc_info.value)


def test_slugify_heading_edge_cases():
    assert slugify_heading("Task Store Architecture") == "task-store-architecture"
    assert (
        slugify_heading("ADR 0001: Harbor Dataset Ingestion!")
        == "adr-0001-harbor-dataset-ingestion"
    )
    assert slugify_heading("Café & Résumé Support (v0.2)") == "cafe-resume-support-v02"
    assert slugify_heading("   Multiple   Spaces   ") == "multiple-spaces"
    assert slugify_heading("Under_scores_and-hyphens") == "under-scores-and-hyphens"


def test_parse_markdown_ast_headings():
    body = "# Main Heading\n\nSome text.\n\n## Sub Section\n\n### Sub Sub Section"
    headings, _ = parse_markdown_ast(body, frontmatter_line_count=5)
    assert len(headings) == 3
    assert headings[0].level == 1
    assert headings[0].text == "Main Heading"
    assert headings[0].slug == "main-heading"
    assert headings[0].line == 6

    assert headings[1].level == 2
    assert headings[1].text == "Sub Section"
    assert headings[1].slug == "sub-section"

    assert headings[2].level == 3
    assert headings[2].text == "Sub Sub Section"


def test_parse_markdown_ast_inline_links():
    body = (
        "Check [Task Shape](../schemas/task-shape.md) and "
        "[Specific Section](../schemas/task-shape.md#field-spec) or "
        "[Anchor Only](#internal-section) and [External Link](https://google.com)."
    )
    _, links = parse_markdown_ast(body, frontmatter_line_count=4)
    assert len(links) == 4

    # Link 1: relative file link
    assert links[0].text == "Task Shape"
    assert links[0].target_path == "../schemas/task-shape.md"
    assert links[0].target_anchor is None
    assert not links[0].is_external

    # Link 2: relative file link with anchor
    assert links[1].text == "Specific Section"
    assert links[1].target_path == "../schemas/task-shape.md"
    assert links[1].target_anchor == "field-spec"
    assert not links[1].is_external

    # Link 3: anchor only
    assert links[2].text == "Anchor Only"
    assert links[2].target_path is None
    assert links[2].target_anchor == "internal-section"
    assert not links[2].is_external

    # Link 4: external URL
    assert links[3].text == "External Link"
    assert links[3].is_external


def test_parse_okf_file_and_directory(sample_populated_kb: Path, tmp_path: Path):
    arch_file = sample_populated_kb / "architectures" / "task-store.md"
    doc = parse_okf_file(arch_file, repo_root=tmp_path)

    assert doc.relative_path == "okf/architectures/task-store.md"
    assert doc.frontmatter.title == "Task Store Architecture"
    assert doc.sha256 is not None
    assert len(doc.headings) == 1
    assert len(doc.inline_links) == 1

    # Reserved index.md is parsed through its dedicated parser.
    docs = parse_okf_directory(sample_populated_kb, repo_root=tmp_path)
    assert len(docs) == 3

    parser = OKFParser(workspace_root=tmp_path)
    p_docs = parser.parse_directory(sample_populated_kb)
    assert len(p_docs) == 3


def test_parse_directory_can_include_ge_index_document(tmp_path: Path):
    index = tmp_path / "index.md"
    index.write_text(
        "---\ntype: index\ntitle: GE Index\n---\n\n# GE Index\n",
        encoding="utf-8",
    )

    documents = parse_okf_directory(tmp_path, include_index_documents=True)

    assert [document.path for document in documents] == [index.resolve()]


def test_parse_directory_does_not_adapt_invalid_ge_index(tmp_path: Path):
    (tmp_path / "index.md").write_text(
        "---\ntitle: Missing Type\n---\n\n# Invalid GE Index\n",
        encoding="utf-8",
    )

    with pytest.raises(ParserError, match="may contain only okf_version"):
        parse_okf_directory(tmp_path, include_index_documents=True)


def test_parse_directory_normalizes_invalid_index_encoding(tmp_path: Path):
    (tmp_path / "index.md").write_bytes(b"\xff")

    with pytest.raises(ParserError, match="not valid UTF-8"):
        parse_okf_directory(tmp_path, include_index_documents=True)


def test_parse_directory_skips_generated_reports_unless_included(tmp_path: Path):
    report = tmp_path / "GRAPH_REPORT.md"
    report.write_text(
        "---\ntype: Report\ntitle: Graph Report\n---\n\n# Graph Report\n",
        encoding="utf-8",
    )

    assert parse_okf_directory(tmp_path) == []

    documents = parse_okf_directory(tmp_path, include_generated_reports=True)
    assert [document.path for document in documents] == [report.resolve()]

    parser = OKFParser(workspace_root=tmp_path)
    assert parser.parse_directory(tmp_path) == []
    assert len(parser.parse_directory(tmp_path, include_generated_reports=True)) == 1


def test_parse_root_index_with_version(tmp_path: Path):
    index = tmp_path / "index.md"
    index.write_text(
        '---\nokf_version: "0.2"\n---\n\n# Catalog\n\n* [Metric](metric.md)\n',
        encoding="utf-8",
    )
    parsed = parse_okf_index_file(index, bundle_root=tmp_path)
    assert parsed.okf_version == "0.2"
    assert parsed.headings[0].text == "Catalog"


def test_parse_root_index_with_bom_and_version(tmp_path: Path):
    index = tmp_path / "index.md"
    index.write_text(
        '\ufeff---\nokf_version: "0.2"\n---\n\n# Catalog\n\n* [Metric](metric.md)\n',
        encoding="utf-8",
    )

    parsed = parse_okf_index_file(index, bundle_root=tmp_path)

    assert parsed.okf_version == "0.2"
    assert parsed.headings[0].text == "Catalog"


def test_parse_log_date_headings(tmp_path: Path):
    log = tmp_path / "log.md"
    log.write_text(
        "# Update Log\n\n## 2026-08-30\n* Added a concept.\n",
        encoding="utf-8",
    )
    parsed = parse_okf_log_file(log)
    assert parsed.entry_dates == ["2026-08-30"]
