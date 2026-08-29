"""Adversarial and stress test suite for ge-okf."""

import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_okf.freshness import FreshnessAuditor
from ge_okf.graph import KnowledgeGraphBuilder
from ge_okf.parser import (
    extract_frontmatter_raw,
    parse_markdown_ast,
    slugify_heading,
)
from ge_okf.validator import OKFValidator, validate_directory, validate_file

# ----------------------------------------------------------------------
# 1. Frontmatter Fuzzing & Malformed YAML
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,content,expected_rule",
    [
        ("empty_file", "", "VAL-S01"),
        ("no_frontmatter", "# Title\nJust body text without frontmatter", "VAL-S01"),
        ("unclosed_delimiter", "---\ntype: concept\ntitle: Test\n", "VAL-S01"),
        (
            "space_before_delimiter",
            "  ---\ntype: concept\ntitle: Test\n---\n# Test",
            "VAL-S04",
        ),
        (
            "newline_before_delimiter",
            "\n---\ntype: concept\ntitle: Test\n---\n# Test",
            "VAL-S01",
        ),
        ("yaml_string_root", '---\n"not a dictionary"\n---\n# Title', "VAL-S01"),
        ("yaml_list_root", "---\n- item1\n- item2\n---\n# Title", "VAL-S01"),
        ("yaml_int_root", "---\n12345\n---\n# Title", "VAL-S01"),
        ("yaml_bool_root", "---\ntrue\n---\n# Title", "VAL-S01"),
        ("yaml_null_root", "---\nnull\n---\n# Title", "VAL-S02"),
        (
            "yaml_syntax_error",
            "---\ntype: [unclosed\ntitle: test\n---\n# Test",
            "VAL-S01",
        ),
        (
            "missing_type",
            "---\ntitle: Missing Type\ndescription: desc\n---\n# Missing Type",
            "VAL-S02",
        ),
        (
            "empty_type",
            "---\ntype: '   '\ntitle: Title\ndescription: desc\n---\n# Title",
            "VAL-S02",
        ),
        (
            "missing_title",
            "---\ntype: concept\ndescription: desc\n---\n# Title",
            "VAL-S03",
        ),
        (
            "empty_title",
            "---\ntype: concept\ntitle: '   '\ndescription: desc\n---\n# Empty",
            "VAL-S03",
        ),
        (
            "missing_description",
            "---\ntype: concept\ntitle: Title\n---\n# Title",
            "VAL-S04",
        ),
        (
            "empty_description",
            "---\ntype: concept\ntitle: Title\ndescription: '   '\n---\n# Title",
            "VAL-S04",
        ),
        (
            "forbidden_extra_field",
            "---\ntype: concept\ntitle: T\ndescription: d\nunknown_key: b\n---\n# T",
            "VAL-S01",
        ),
        (
            "invalid_status_enum",
            "---\ntype: concept\ntitle: T\ndescription: d\nstatus: inv\n---\n# T",
            "VAL-S07",
        ),
        (
            "scalar_tags",
            "---\ntype: concept\ntitle: T\ndescription: d\ntags: s\n---\n# T",
            "VAL-S08",
        ),
        (
            "scalar_depends_on",
            "---\ntype: concept\ntitle: T\ndescription: d\ndepends_on: s\n---\n# T",
            "VAL-S08",
        ),
        (
            "invalid_date_string",
            "---\ntype: concept\ntitle: T\ndescription: d\ntimestamp: bad\n---\n# T",
            "VAL-S05",
        ),
        (
            "invalid_stale_after_string",
            "---\ntype: concept\ntitle: T\ndescription: d\nstale_after: bad\n---\n# T",
            "VAL-S06",
        ),
    ],
)
def test_frontmatter_fuzz_cases(
    tmp_path: Path, name: str, content: str, expected_rule: str
):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)
    p = okf_dir / f"{name}.md"
    p.write_text(content, encoding="utf-8")

    val = OKFValidator(repo_root=tmp_path)
    doc, errs = val.validate_file_schema(p)

    assert not (doc is not None and len(errs) == 0), (
        f"Fuzz case {name} unexpectedly passed validation"
    )
    rules = {e.rule_id for e in errs}
    assert expected_rule in rules, (
        f"Expected rule {expected_rule} in {rules} for {name}"
    )


def test_frontmatter_utf8_bom_and_crlf(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    # UTF-8 BOM
    bom_file = okf_dir / "bom.md"
    bom_bytes = (
        b"\xef\xbb\xbf---\n"
        b"type: concept\n"
        b"title: BOM Test\n"
        b"description: BOM test\n"
        b"---\n# BOM Test\n"
    )
    bom_file.write_bytes(bom_bytes)
    report = validate_file(bom_file, repo_root=tmp_path, strict=False)
    assert report.valid, f"BOM file failed validation: {report.errors}"

    # CRLF
    crlf_file = okf_dir / "crlf.md"
    crlf_bytes = (
        b"---\r\n"
        b"type: concept\r\n"
        b"title: CRLF Test\r\n"
        b"description: CRLF test\r\n"
        b"---\r\n# CRLF Test\r\n"
    )
    crlf_file.write_bytes(crlf_bytes)
    report_crlf = validate_file(crlf_file, repo_root=tmp_path, strict=False)
    assert report_crlf.valid, f"CRLF file failed validation: {report_crlf.errors}"


def test_frontmatter_non_utf8_binary_rejected(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)
    bad_file = okf_dir / "bad_binary.md"
    bad_file.write_bytes(b"\x80\x81\x82\xff\xfe")

    val = OKFValidator(repo_root=tmp_path)
    doc, errs = val.validate_file_schema(bad_file)
    assert doc is None
    assert any(e.rule_id == "VAL-S01" and "not valid UTF-8" in e.message for e in errs)


# ----------------------------------------------------------------------
# 2. Markdown AST Tokens, Code Blocks & Anchor Slugs
# ----------------------------------------------------------------------


def test_markdown_code_block_delimiter_isolation():
    doc_content = textwrap.dedent("""
    ---
    type: concept
    title: Code Block Delimiter
    description: Verifying delimiters inside code blocks are not treated as frontmatter
    ---
    # Code Block Delimiter

    ```yaml
    ---
    key: value
    ---
    ```

    ---

    Horizontal rule above.
    """).strip()

    raw_fm, body, lines = extract_frontmatter_raw(doc_content)
    assert "type: concept" in raw_fm
    assert "key: value" not in raw_fm
    assert lines == 5

    headings, links = parse_markdown_ast(body, frontmatter_line_count=lines)
    assert len(headings) == 1
    assert headings[0].slug == "code-block-delimiter"
    assert headings[0].line == 6


def test_markdown_slugify_heading_comprehensive():
    cases = [
        ("Simple Heading", "simple-heading"),
        (
            "Heading with Punctuation: v0.2, (Alpha) - #1!",
            "heading-with-punctuation-v02-alpha-1",
        ),
        ("Café & Crème Brûlée", "cafe-creme-brulee"),
        ("Using `docker run` command", "using-docker-run-command"),
        ("**Bold** and *Italic*", "bold-and-italic"),
        ("🚀 Launch Procedure", "launch-procedure"),
        ("--- Multiple --- Hyphens ---", "multiple-hyphens"),
        ("ADR-0001: Seams & Boundaries", "adr-0001-seams-boundaries"),
    ]
    for raw, expected in cases:
        assert slugify_heading(raw) == expected, f"Failed slugifying: {raw}"


def test_markdown_nested_structures_and_links(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    target_file = okf_dir / "target.md"
    target_file.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Target Concept
        description: Target concept for links
        ---
        # Target Concept

        ## Nested Section

        ## Another Section
        """).strip(),
        encoding="utf-8",
    )

    source_file = okf_dir / "source.md"
    source_file.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Source Concept
        description: Source concept testing nested links
        depends_on:
          - okf/target.md
        ---
        # Source Concept

        - Top list item
          - Nested item with [Valid Target](okf/target.md#nested-section)
          - Deep item with [Broken Anchor](okf/target.md#non-existent-section)

        > Blockquote with [Valid Section](okf/target.md#another-section)

        | Col 1 | Col 2 |
        |---|---|
        | [Broken File](okf/missing_file.md) | Cell 2 |

        ```markdown
        [Not A Real Link](okf/fake.md)
        ```
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
    assert not report.valid

    # Check that missing file is caught with LNK-002
    assert any(
        e.rule_id == "LNK-002" and "okf/missing_file.md" in e.message
        for e in report.errors
    )
    # Check that broken anchor is caught with LNK-003
    assert any(
        w.rule_id == "LNK-003" and "#non-existent-section" in w.message
        for w in report.warnings
    )
    # Check that fake link inside code block was NOT reported
    assert not any("fake.md" in (e.message or "") for e in report.errors)


# ----------------------------------------------------------------------
# 3. Cycles, DAG Diamonds & Orphan Detection
# ----------------------------------------------------------------------


def test_self_dependency_cycle_detected(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    (okf_dir / "self_loop.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Self Loop
        description: Self dependency concept
        depends_on:
          - okf/self_loop.md
        ---
        # Self Loop
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
    assert not report.valid
    assert any(
        e.rule_id == "LNK-005" and "okf/self_loop.md" in e.message
        for e in report.errors
    )


def test_three_node_cycle_detected(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    for curr, nxt in [("a", "b"), ("b", "c"), ("c", "a")]:
        (okf_dir / f"node_{curr}.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Node {curr.upper()}
            description: Node {curr}
            depends_on:
              - okf/node_{nxt}.md
            ---
            # Node {curr.upper()}
            """).strip(),
            encoding="utf-8",
        )

    report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
    assert not report.valid
    assert any(e.rule_id == "LNK-005" for e in report.errors)


def test_dag_diamond_is_not_cycle(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    (okf_dir / "top.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Top Node
        description: Top of diamond
        depends_on:
          - okf/left.md
          - okf/right.md
        ---
        # Top Node
        """).strip(),
        encoding="utf-8",
    )
    (okf_dir / "left.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Left Node
        description: Left of diamond
        depends_on:
          - okf/bottom.md
        ---
        # Left Node
        """).strip(),
        encoding="utf-8",
    )
    (okf_dir / "right.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Right Node
        description: Right of diamond
        depends_on:
          - okf/bottom.md
        ---
        # Right Node
        """).strip(),
        encoding="utf-8",
    )
    (okf_dir / "bottom.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Bottom Node
        description: Bottom of diamond
        ---
        # Bottom Node
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
    assert report.valid
    assert report.error_count == 0


def test_orphan_detection_and_exemptions(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    # 1. Isolated concept (should warn LNK-004)
    (okf_dir / "lonely.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Lonely Concept
        description: Isolated concept
        ---
        # Lonely Concept
        """).strip(),
        encoding="utf-8",
    )

    # 2. Index and README exemptions (should NOT warn)
    (okf_dir / "index.md").write_text(
        textwrap.dedent("""
        ---
        type: index
        title: OKF Index
        description: OKF Index
        ---
        # OKF Index
        """).strip(),
        encoding="utf-8",
    )
    (okf_dir / "README.md").write_text(
        textwrap.dedent("""
        ---
        type: index
        title: OKF Readme
        description: OKF Readme
        ---
        # OKF Readme
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
    orphan_files = [w.file_path for w in report.warnings if w.rule_id == "LNK-004"]
    assert "okf/lonely.md" in orphan_files
    assert "okf/index.md" not in orphan_files
    assert "okf/README.md" not in orphan_files


# ----------------------------------------------------------------------
# 4. Legacy Redirection & Freshness Engine
# ----------------------------------------------------------------------


def test_legacy_redirection_verification(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(exist_ok=True)

    (okf_dir / "canonical.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Canonical Concept
        description: Canonical destination
        ---
        # Canonical Concept
        """).strip(),
        encoding="utf-8",
    )

    # Valid legacy redirection
    (docs_dir / "valid_legacy.md").write_text(
        textwrap.dedent("""
        ---
        deprecated: true
        canonical_okf_path: okf/canonical.md
        ---
        # Old Doc
        """).strip(),
        encoding="utf-8",
    )

    # Broken legacy redirection (missing target)
    (docs_dir / "broken_legacy.md").write_text(
        textwrap.dedent("""
        ---
        deprecated: true
        canonical_okf_path: okf/non_existent.md
        ---
        # Old Broken Doc
        """).strip(),
        encoding="utf-8",
    )

    # Missing canonical_okf_path field
    (docs_dir / "unlinked_legacy.md").write_text(
        textwrap.dedent("""
        ---
        deprecated: true
        ---
        # Old Unlinked Doc
        """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(okf_dir, legacy_dirs=[docs_dir])

    assert not report.valid
    lnk006_errors = [e for e in report.errors if e.rule_id == "LNK-006"]
    assert len(lnk006_errors) == 2
    error_files = {e.file_path for e in lnk006_errors}
    assert "docs/broken_legacy.md" in error_files
    assert "docs/unlinked_legacy.md" in error_files


def test_freshness_hard_expiration_and_transitive_staleness(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)

    now = datetime.now(UTC)
    past_date = (now - timedelta(days=20)).date().isoformat()
    future_date = (now + timedelta(days=60)).date().isoformat()

    (okf_dir / "expired.md").write_text(
        textwrap.dedent(f"""
        ---
        type: concept
        title: Expired Doc
        description: Expired doc
        stale_after: {past_date}
        ---
        # Expired Doc
        """).strip(),
        encoding="utf-8",
    )

    (okf_dir / "dependent.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Dependent Doc
        description: Dependent doc
        depends_on:
          - okf/expired.md
        ---
        # Dependent Doc
        """).strip(),
        encoding="utf-8",
    )

    (okf_dir / "fresh.md").write_text(
        textwrap.dedent(f"""
        ---
        type: concept
        title: Fresh Doc
        description: Fresh doc
        stale_after: {future_date}
        ---
        # Fresh Doc
        """).strip(),
        encoding="utf-8",
    )

    builder = KnowledgeGraphBuilder(workspace_root=tmp_path)
    kg = builder.build_from_directory(okf_dir)

    auditor = FreshnessAuditor(workspace_root=tmp_path)
    report = auditor.audit(kg, as_of=now)

    assert not report.is_fresh
    assert report.overall_status == "STALE"
    reasons = {item.reason for item in report.items}
    assert "HARD_EXPIRED" in reasons
    assert "TRANSITIVE_DEPENDENCY_STALE" in reasons
