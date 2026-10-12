"""Unit tests for Graphify structural knowledge graph builder and exporters."""

import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from ge_okf.graph import (
    KnowledgeGraphBuilder,
    _write_output,
    build_knowledge_graph,
    export_all,
    export_graph_report,
)


def test_build_knowledge_graph(sample_populated_kb: Path, tmp_path: Path):
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    assert len(kg.nodes) >= 5
    assert len(kg.edges) >= 3
    assert kg.graph.is_dag
    assert "architectures" in kg.graph.domains
    assert "okf/INDEX.md" in {node.id for node in kg.nodes}


def test_graph_includes_lowercase_ge_index_document(tmp_path: Path):
    okf_root = tmp_path / "okf"
    okf_root.mkdir()
    index = okf_root / "index.md"
    index.write_text(
        "---\ntype: index\ntitle: GE Index\n---\n\n# GE Index\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(okf_root, workspace_root=tmp_path)

    assert [node.id for node in graph.nodes] == ["okf/index.md"]


def test_graph_adapts_canonical_root_and_nested_indexes(tmp_path: Path):
    okf_root = tmp_path / "okf"
    nested = okf_root / "metrics"
    nested.mkdir(parents=True)
    (okf_root / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n# Catalog\n\n* [Metrics](metrics/)\n',
        encoding="utf-8",
    )
    (nested / "index.md").write_text(
        "# Metrics\n\n* [Latency](latency.md)\n",
        encoding="utf-8",
    )
    (nested / "latency.md").write_text(
        "---\ntype: Metric\n---\n\n# Latency\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(okf_root, workspace_root=tmp_path)

    node_ids = {node.id for node in graph.nodes}
    assert {"okf/index.md", "okf/metrics/index.md"} <= node_ids
    assert any(
        edge.source == "okf/index.md" and edge.target == "okf/metrics/index.md"
        for edge in graph.edges
    )
    assert graph.graph.connected_components_count == 1


def test_graph_reports_disconnected_components(
    temp_okf_workspace: Path, tmp_path: Path
):
    for index, domain in enumerate(("architectures", "schemas"), start=1):
        concept = temp_okf_workspace / domain / f"isolated-{index}.md"
        concept.write_text(
            "---\n"
            f"type: {domain[:-1]}\n"
            f"title: Isolated {index}\n"
            "description: A deliberately disconnected concept.\n"
            "---\n"
            f"# Isolated {index}\n",
            encoding="utf-8",
        )

    kg = build_knowledge_graph(temp_okf_workspace, workspace_root=tmp_path)

    assert kg.graph.connected_components_count == 2


def test_graph_preserves_source_scopes_without_filesystem_edges(
    temp_okf_workspace: Path, tmp_path: Path
):
    source_file = temp_okf_workspace / "references" / "query.sql"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("SELECT 1;\n", encoding="utf-8")
    concept = temp_okf_workspace / "architectures" / "scoped-source.md"
    concept.write_text(
        "---\n"
        "type: Architecture\n"
        "title: Scoped Source\n"
        "sources:\n"
        "  - id: query-population\n"
        "    resource: all queries in BigQuery project X\n"
        "  - resource: ../references/query.sql\n"
        "  - resource: https://example.com/source\n"
        "---\n\n"
        "# Scoped Source\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(temp_okf_workspace, workspace_root=tmp_path)
    concept_node = next(node for node in graph.nodes if node.id.endswith(concept.name))
    source_targets = {
        edge.target
        for edge in graph.edges
        if edge.source == concept_node.id and edge.relation == "sources_from"
    }

    assert "all queries in BigQuery project X" not in source_targets
    assert "okf/references/query.sql" in source_targets
    assert "https://example.com/source" in source_targets
    assert concept_node.metadata["source_descriptors"] == [
        {"id": "query-population", "resource": "all queries in BigQuery project X"}
    ]


def test_graph_resolves_bundle_absolute_source_in_nested_bundle(tmp_path: Path):
    bundle = tmp_path / "fixtures" / "nested-bundle"
    concept = bundle / "architecture" / "concept.md"
    concept.parent.mkdir(parents=True)
    (bundle / "shared.txt").write_text("source\n", encoding="utf-8")
    concept.write_text(
        "---\n"
        "type: Architecture\n"
        "sources:\n"
        "  - resource: /shared.txt\n"
        "---\n\n"
        "# Concept\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(bundle, workspace_root=tmp_path)
    source_edges = [edge for edge in graph.edges if edge.relation == "sources_from"]

    assert [edge.target for edge in source_edges] == [
        "fixtures/nested-bundle/shared.txt"
    ]


def test_graph_normalizes_existing_parent_relative_links_in_nested_workspace(
    tmp_path: Path,
):
    canonical = tmp_path / "checkout"
    workspace = canonical / ".worktrees" / "branch"
    concept = workspace / "okf" / "agents" / "README.md"
    source = workspace / "packages" / "ge-core" / "catalog.py"
    canonical_source = canonical / "packages" / "ge-core" / "catalog.py"
    concept.parent.mkdir(parents=True)
    source.parent.mkdir(parents=True)
    canonical_source.parent.mkdir(parents=True)
    source.write_text("# active worktree source\n", encoding="utf-8")
    canonical_source.write_text("# canonical source\n", encoding="utf-8")
    concept.write_text(
        "---\n"
        "type: Index\n"
        "title: Agents\n"
        "description: Agent catalog index.\n"
        "---\n\n"
        "# Agents\n\n[Catalog](../../packages/ge-core/catalog.py)\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(workspace / "okf", workspace_root=workspace)

    assert "packages/ge-core/catalog.py" in {node.id for node in graph.nodes}
    assert "../../packages/ge-core/catalog.py" not in {node.id for node in graph.nodes}


def test_graph_algorithms(sample_populated_kb: Path, tmp_path: Path):
    builder = KnowledgeGraphBuilder(
        workspace_root=tmp_path, okf_root=sample_populated_kb
    )
    builder.build_from_directory(sample_populated_kb)

    # In/Out Degree
    arch_id = "okf/architectures/task-store.md"
    schema_id = "okf/schemas/task-shape.md"

    assert builder.out_degree(arch_id) >= 1
    assert builder.in_degree(schema_id) >= 1

    # Hub nodes
    hubs = builder.get_hub_nodes(top_n=3)
    assert len(hubs) >= 1

    # Cycle check on sample DAG
    is_dag, cycles = builder.check_cycles()
    assert is_dag
    assert len(cycles) == 0

    # Transitive dependencies
    deps = builder.get_transitive_dependencies(arch_id)
    assert schema_id in deps

    # Transitive dependents
    dependents = builder.get_transitive_dependents(schema_id)
    assert arch_id in dependents


def test_graph_export_json(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "out"
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    builder = KnowledgeGraphBuilder(workspace_root=tmp_path)
    builder._nodes = {n.id: n for n in kg.nodes}
    builder._edges = list(kg.edges)

    json_file = out_dir / "graph.json"
    content = builder.export_json(json_file)
    assert json_file.exists()

    data = json.loads(content)
    assert data["directed"] is True
    assert "nodes" in data
    assert "links" in data
    assert len(data["nodes"]) == len(kg.nodes)


def test_graph_export_jsonl(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "out"
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    builder = KnowledgeGraphBuilder(workspace_root=tmp_path)
    builder._nodes = {n.id: n for n in kg.nodes}
    builder._edges = list(kg.edges)

    jsonl_file = out_dir / "graph.jsonl"
    builder.export_jsonl(jsonl_file)
    assert jsonl_file.exists()

    lines = jsonl_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 1 + len(kg.nodes) + len(kg.edges)
    header = json.loads(lines[0])
    assert header["type"] == "graph_header"


def test_write_output_streams_an_iterable_of_chunks_instead_of_one_string(
    tmp_path: Path,
):
    path = tmp_path / "streamed.txt"
    _write_output(path, (chunk for chunk in ["first\n", "second\n", "third\n"]))

    assert path.read_text(encoding="utf-8") == "first\nsecond\nthird\n"
    assert not list(tmp_path.glob(".*.tmp"))


def test_graph_marks_expired_concepts_stale_at_extraction_time(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "expired.md").write_text(
        """---
title: Expired concept
type: architecture
status: stable
description: A concept whose freshness deadline has passed.
timestamp: 2025-01-01T00:00:00Z
stale_after: 2025-01-02T00:00:00Z
---

# Expired concept
""",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(okf_dir, workspace_root=tmp_path)

    expired = next(node for node in graph.nodes if node.id == "okf/expired.md")
    assert expired.is_stale is True
    assert datetime.fromisoformat(graph.graph.extracted_at) > datetime.fromisoformat(
        "2025-01-02T00:00:00+00:00"
    )


def test_graph_export_graphml(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "out"
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    builder = KnowledgeGraphBuilder(workspace_root=tmp_path)
    builder._nodes = {n.id: n for n in kg.nodes}
    builder._edges = list(kg.edges)

    graphml_file = out_dir / "graph.graphml"
    xml_str = builder.export_graphml(graphml_file)
    assert graphml_file.exists()

    root = ET.fromstring(xml_str)
    assert root.tag.endswith("graphml")


def test_graph_export_markdown_report(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "out"
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    report_file = out_dir / "GRAPH_REPORT.md"
    export_graph_report(kg, report_file)
    assert report_file.exists()

    md_content = report_file.read_text(encoding="utf-8")
    assert "# OKF Structural Knowledge Graph Report" in md_content
    assert "Graph Metrics Overview" in md_content
    assert "Top Hub Concepts" in md_content


@pytest.mark.parametrize(
    "name", ["graph.json", "graph.jsonl", "graph.graphml", "GRAPH_REPORT.md"]
)
def test_export_replaces_a_symlinked_output_instead_of_writing_through_it(
    sample_populated_kb: Path, tmp_path: Path, name: str
):
    out_dir = tmp_path / "okf_out"
    out_dir.mkdir()
    target = tmp_path / "outside.env"
    target.write_text("SECRET=keep\n", encoding="utf-8")
    (out_dir / name).symlink_to(target)
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)

    export_all(kg, out_dir, format="all", workspace_root=tmp_path)

    assert target.read_text(encoding="utf-8") == "SECRET=keep\n"
    assert not (out_dir / name).is_symlink()
    assert (out_dir / name).stat().st_size > 0
    assert not list(out_dir.glob(".*.tmp"))


def test_export_all_refuses_a_symlinked_output_directory(
    sample_populated_kb: Path, tmp_path: Path
):
    real_dir = tmp_path / "okf_real"
    real_dir.mkdir()
    out_dir = tmp_path / "okf_out"
    out_dir.symlink_to(real_dir)
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)

    with pytest.raises(ValueError, match="symlink"):
        export_all(kg, out_dir, format="all", workspace_root=tmp_path)

    assert not any(real_dir.iterdir())


def test_export_all_helper(sample_populated_kb: Path, tmp_path: Path):
    out_dir = tmp_path / "export_all_out"
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    written = export_all(kg, out_dir, format="all", workspace_root=tmp_path)

    assert "json" in written
    assert "jsonl" in written
    assert "graphml" in written
    assert "report" in written
    for path in written.values():
        assert path.exists()


_HTML_DATA_OPEN = '<script type="application/x-ndjson" id="okf-graph-data">\n'


def _split_html_page(page: str) -> tuple[str, str]:
    """Return the page with its data block emptied, and the block's text."""
    head, rest = page.split(_HTML_DATA_OPEN, 1)
    block, tail = rest.split("</script>", 1)
    return head + _HTML_DATA_OPEN + "</script>" + tail, block


def _html_records(block: str) -> list[dict[str, Any]]:
    """Parse the data block's one-record-per-line JSON."""
    return [json.loads(line) for line in block.splitlines() if line]


def _export_html_page(okf_root: Path, tmp_path: Path, out_name: str = "out") -> str:
    """Build the bundle's graph, export it as HTML and return the page text."""
    kg = build_knowledge_graph(okf_root, workspace_root=tmp_path)
    written = export_all(
        kg, tmp_path / out_name, format="html", workspace_root=tmp_path
    )
    return written["html"].read_text(encoding="utf-8")


def _viewer_text() -> str:
    """Return the packaged viewer page that export_html fills."""
    return files("ge_okf").joinpath("graph_viewer.html").read_text(encoding="utf-8")


def test_export_all_writes_html_only_when_asked(
    sample_populated_kb: Path, tmp_path: Path
):
    """`html` is its own format; `all` keeps writing the four hook-built exports."""
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)

    only_html = export_all(
        kg, tmp_path / "html_out", format="html", workspace_root=tmp_path
    )
    everything = export_all(
        kg, tmp_path / "all_out", format="all", workspace_root=tmp_path
    )

    assert only_html == {"html": (tmp_path / "html_out" / "graph.html").resolve()}
    assert [path.name for path in (tmp_path / "html_out").iterdir()] == ["graph.html"]
    assert list(everything) == ["json", "jsonl", "graphml", "report"]
    assert not (tmp_path / "all_out" / "graph.html").exists()


def test_graph_export_html_embeds_every_node_and_edge_exactly_once(
    sample_populated_kb: Path, tmp_path: Path
):
    """The page carries one header and each node and edge of the graph once."""
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)
    written = export_all(kg, tmp_path / "out", format="html", workspace_root=tmp_path)
    _, block = _split_html_page(written["html"].read_text(encoding="utf-8"))
    records = _html_records(block)

    headers = [r["data"] for r in records if r["type"] == "graph_header"]
    node_ids = [r["data"]["id"] for r in records if r["type"] == "node"]
    edge_keys = [
        (r["data"]["source"], r["data"]["target"], r["data"]["relation"])
        for r in records
        if r["type"] == "edge"
    ]

    assert len(headers) == 1
    assert headers[0]["extracted_at"] == kg.graph.extracted_at
    assert headers[0]["node_count"] == len(kg.nodes) == len(node_ids)
    assert headers[0]["edge_count"] == len(kg.edges) == len(edge_keys)
    assert node_ids == [node.id for node in kg.nodes]
    assert len(set(node_ids)) == len(node_ids)
    assert edge_keys == [(e.source, e.target, e.relation.value) for e in kg.edges]
    assert len(set(edge_keys)) == len(edge_keys)


def test_graph_export_html_escapes_text_that_would_close_the_data_block(
    tmp_path: Path,
):
    """Note text holding markup, quotes or separators stays inside the data block."""
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "hostile.md").write_text(
        "---\n"
        "type: architecture\n"
        "title: 'Bad </script><script>alert(1)</script> <!-- \"q\" & it''s'\n"
        'description: "Line\\u2028sep </script>"\n'
        'tags: ["</script>", "a&b"]\n'
        "depends_on:\n"
        '  - "okf/missing<x>.md"\n'
        "sources:\n"
        '  - resource: "https://example.com/?a=1&b=<2>"\n'
        "---\n\n"
        "# Bad\n",
        encoding="utf-8",
    )

    page = _export_html_page(okf_dir, tmp_path)
    outside, block = _split_html_page(page)
    nodes = {
        r["data"]["id"]: r["data"] for r in _html_records(block) if r["type"] == "node"
    }
    hostile = nodes["okf/hostile.md"]

    assert page.count("</script") == _viewer_text().count("</script")
    assert outside == _viewer_text().replace("__OKF_GRAPH_RECORDS__\n", "")
    assert not {"<", ">", "&", " "} & set(block)
    assert hostile["label"] == 'Bad </script><script>alert(1)</script> <!-- "q" & it\'s'
    assert hostile["description"] == "Line sep </script>"
    assert hostile["tags"] == ["</script>", "a&b"]
    assert {"okf/missing<x>.md", "https://example.com/?a=1&b=<2>"} <= set(nodes)


def test_graph_export_html_page_outside_the_data_block_is_the_static_viewer(
    sample_populated_kb: Path, tmp_path: Path
):
    """No graph text is written into markup: only the data block differs."""
    other = tmp_path / "other" / "okf"
    other.mkdir(parents=True)
    (other / "lonely.md").write_text(
        "---\ntype: concept\ntitle: Lonely <b>note</b>\n---\n\n# Lonely\n",
        encoding="utf-8",
    )

    populated, populated_block = _split_html_page(
        _export_html_page(sample_populated_kb, tmp_path)
    )
    lonely, lonely_block = _split_html_page(
        _export_html_page(other, tmp_path / "other")
    )

    assert populated_block != lonely_block
    assert populated == lonely
    assert populated == _viewer_text().replace("__OKF_GRAPH_RECORDS__\n", "")


def test_graph_export_html_is_self_contained_for_offline_use(
    temp_okf_workspace: Path, tmp_path: Path
):
    """The page names no outside resource and never writes data as markup."""
    (temp_okf_workspace / "architectures" / "linked.md").write_text(
        "---\n"
        "type: architecture\n"
        "title: Linked\n"
        "sources:\n"
        "  - resource: https://example.com/source\n"
        "---\n\n"
        "# Linked\n",
        encoding="utf-8",
    )

    outside, block = _split_html_page(_export_html_page(temp_okf_workspace, tmp_path))

    assert "https://example.com/source" in block
    for forbidden in (
        "http://",
        "https://",
        "src=",
        "<link",
        "@import",
        "url(",
        "fetch(",
        "XMLHttpRequest",
        "innerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
    ):
        assert forbidden not in outside, forbidden


def test_graph_export_html_hides_domains_that_hold_no_note_by_default(
    sample_populated_kb: Path, tmp_path: Path
):
    """Domains made only of referenced targets start hidden but stay embedded."""
    _, block = _split_html_page(_export_html_page(sample_populated_kb, tmp_path))
    records = _html_records(block)
    views = [r["data"] for r in records if r["type"] == "view"]
    domains = {r["data"]["domain"] for r in records if r["type"] == "node"}

    assert views == [{"hidden_domains": ["codebase", "legacy"]}]
    assert {"codebase", "legacy", "architectures", "schemas", "adrs", "root"} <= domains


def test_export_html_replaces_a_symlinked_output_instead_of_writing_through_it(
    sample_populated_kb: Path, tmp_path: Path
):
    """A symlink planted at graph.html is replaced by a regular file."""
    out_dir = tmp_path / "okf_out"
    out_dir.mkdir()
    target = tmp_path / "outside.env"
    target.write_text("SECRET=keep\n", encoding="utf-8")
    (out_dir / "graph.html").symlink_to(target)
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)

    export_all(kg, out_dir, format="html", workspace_root=tmp_path)

    assert target.read_text(encoding="utf-8") == "SECRET=keep\n"
    assert not (out_dir / "graph.html").is_symlink()
    assert (out_dir / "graph.html").stat().st_size > 0
    assert not list(out_dir.glob(".*.tmp"))


def test_export_html_keeps_the_previous_file_when_the_stream_fails(
    sample_populated_kb: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failure partway through the records leaves the earlier page untouched."""
    out_dir = tmp_path / "okf_out"
    out_dir.mkdir()
    (out_dir / "graph.html").write_text("previous page\n", encoding="utf-8")
    kg = build_knowledge_graph(sample_populated_kb, workspace_root=tmp_path)

    def failing_records(self: KnowledgeGraphBuilder) -> Iterator[dict[str, Any]]:
        """Yield one record, then fail as a broken node dump would."""
        yield {"type": "graph_header", "data": {}}
        raise RuntimeError("record stream broke")

    monkeypatch.setattr(KnowledgeGraphBuilder, "_jsonl_records", failing_records)

    with pytest.raises(RuntimeError, match="record stream broke"):
        export_all(kg, out_dir, format="html", workspace_root=tmp_path)

    assert (out_dir / "graph.html").read_text(encoding="utf-8") == "previous page\n"
    assert not list(out_dir.glob(".*.tmp"))


def test_graph_viewer_script_is_valid_javascript(tmp_path: Path):
    """Node parses the viewer's inline script, so a syntax error cannot ship."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    script = _viewer_text().rsplit("<script>\n", 1)[1].rsplit("</script>", 1)[0]
    path = tmp_path / "viewer.js"
    path.write_text(script, encoding="utf-8")

    result = subprocess.run(
        [node, "--check", str(path)], capture_output=True, text=True, check=False
    )

    assert "getElementById" in script
    assert result.returncode == 0, result.stderr


def _nested_strings(value: Any, depth: int = 0) -> Iterator[tuple[int, str]]:
    """Yield every string in a JSON value with the depth it sits at."""
    if isinstance(value, str):
        yield depth, value
    elif isinstance(value, dict | list):
        children = value.values() if isinstance(value, dict) else value
        for child in children:
            yield from _nested_strings(child, depth + 1)


def test_graph_viewer_search_indexes_strings_nested_in_a_record(
    sample_populated_kb: Path, tmp_path: Path
):
    """Search finds text the details panel shows from inside a nested field."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not on PATH")
    note = sample_populated_kb / "architectures" / "task-store.md"
    generated = (
        'generated:\n  by: "process:okf-protocol-sync"\n'
        '  at: "2026-09-03T18:47:09-04:00"\n'
    )
    note.write_text(
        note.read_text(encoding="utf-8").replace(
            "status: stable\n", f"status: stable\n{generated}"
        ),
        encoding="utf-8",
    )
    _, block = _split_html_page(_export_html_page(sample_populated_kb, tmp_path))
    record, nested = next(
        (record["data"], text)
        for record in _html_records(block)
        if record["type"] == "node"
        for depth, text in _nested_strings(record["data"])
        if depth >= 3 and text.strip()
    )
    assert nested == "process:okf-protocol-sync"
    script = _viewer_text().rsplit("<script>\n", 1)[1]
    function = script[script.index("function searchText(data) {") :].split("\n}\n")[0]
    path = tmp_path / "search.js"
    path.write_text(
        f"{function}\n}}\nprocess.stdout.write(searchText({json.dumps(record)}));\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [node, str(path)], capture_output=True, text=True, check=True
    )

    assert nested.lower() in result.stdout


def test_graph_viewer_stacks_its_panels_in_a_narrow_window():
    """Below the breakpoint the side panels stack, so the canvas keeps a width."""
    style = _viewer_text().split("<style>", 1)[1].split("</style>", 1)[0]

    assert "grid-template-columns: 230px minmax(0, 1fr) 340px" in style
    narrow = style.split("@media (max-width: 900px) {", 1)[1]
    assert "main { grid-template-columns: minmax(0, 1fr); }" in narrow
    assert "#stage { height: 70vh; }" in narrow


def _note_with_verified(tmp_path: Path, verified: str) -> Path:
    """A stable note whose `verified` frontmatter is *verified*, in its own tree."""
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "note.md").write_text(
        f"""---
title: A note
type: architecture
status: stable
description: A note with verification records.
{verified}---

# A note
""",
        encoding="utf-8",
    )
    return okf_dir


_DEPENDENCY_ONLY = """  - by: "claude/a"
    at: "2026-10-12T00:00:00Z"
    method: "Dependency-only: searched, not read."
    status: unknown
"""
_PASSED = """  - by: "claude/b"
    at: "2026-10-01T00:00:00Z"
    method: "Read against the code."
    status: pass
"""


def _tier_of(okf_dir: Path, tmp_path: Path) -> str:
    """The trust tier the graph gives the note written by `_note_with_verified`."""
    graph = build_knowledge_graph(okf_dir, workspace_root=tmp_path)
    node = next(node for node in graph.nodes if node.id == "okf/note.md")
    return str(getattr(node.trust_tier, "value", node.trust_tier))


def test_a_dependency_only_record_alone_leaves_a_note_unverified(tmp_path: Path):
    """An `unknown` record claims no check, so it confirms nothing by itself."""
    okf_dir = _note_with_verified(tmp_path, "verified:\n" + _DEPENDENCY_ONLY)

    assert _tier_of(okf_dir, tmp_path) == "unverified"


def test_a_dependency_only_record_beside_a_passing_one_keeps_the_note_confirmed(
    tmp_path: Path,
):
    """A dependency-only record above an older passing one leaves the note confirmed."""
    okf_dir = _note_with_verified(tmp_path, "verified:\n" + _DEPENDENCY_ONLY + _PASSED)

    assert _tier_of(okf_dir, tmp_path) == "machine_confirmed"
