---
type: schema
title: "Schema: Graphify Structural Knowledge Graph Specification"
description: "Formal data models for GraphNode, GraphEdge, KnowledgeGraph, and multi-format exporters (JSON, JSONL, GraphML)."
resource: "packages/ge-okf/src/ge_okf/graph.py"
tags:
  - schema
  - graphify
  - knowledge-graph
  - graphml
  - jsonl
  - network-analysis
status: stable
sources:
  - resource: "packages/ge-okf/src/ge_okf/models.py"
  - resource: "packages/ge-okf/src/ge_okf/graph.py"
generated:
  by: "process:okf-protocol-sync"
  at: "2026-09-30T14:20:36Z"
verified:
  by: "okf-graph-on-main"
  at: "2026-09-30T17:51:29Z"
  method: "Output-dir symlink and git-am coverage (2026-09-30): the export section now says export_all refuses an output directory that is itself a symlink (closing the gap between the hooks' check and the background write) and that the JSONL exporter writes one record at a time instead of building the whole file in memory; also names `git am` alongside pull/merge/checkout/commit/rebase, since post-commit does not run for git am and the hooks now add post-applypatch. Re-read against graph.py export_all, graph.py export_jsonl/_write_output and .githooks/post-applypatch. test_export_all_refuses_a_symlinked_output_directory and test_write_output_streams_an_iterable_of_chunks_instead_of_one_string red then green. Earlier: Symlinked outputs (2026-09-30): the export section says each file is written fresh and renamed into place, so a symlink at an output path is replaced, not followed, and the hooks skip a symlinked okf/; re-read against graph.py _write_output and .githooks/okf-graph-refresh. Earlier: Graph auto-refresh (2026-09-30): the export section says the shared hooks rebuild the ignored exports after a pull, merge, checkout or rebase. Earlier: Graph exports ignored (2026-09-30): the Export Formats section now says the four files land in okf/ by default and are git-ignored, generated locally and never committed; re-read against cli.py graph_cmd defaults, graph.py export paths and .gitignore. Earlier: PR346 nested-worktree normalization plus PR348 deterministic graph regeneration, package tests, freshness, impact, and strict validation"
  status: pass
stale_after: "2027-08-29T00:00:00Z"
related:
  - "okf/schemas/okf-frontmatter-v02.md"
depends_on: []
implements: []
supersedes: []
---

# Schema: Graphify Structural Knowledge Graph Specification

## Data Models for Graphify Structural Knowledge Graph

The `ge-okf` graph extraction engine is an optional General Environments
enhancement over OKF v0.2. Canonical relationships remain untyped Markdown
links; this profile additionally converts typed GE frontmatter relations into a
rich topological graph. The core entities are defined in
`packages/ge-okf/src/ge_okf/models.py`:

One extraction timestamp is shared by graph metadata and node construction.
Concepts whose `stale_after` precedes that timestamp serialize with
`is_stale: true` consistently in JSON, JSONL, GraphML, and the Markdown report.

```python
class GraphNode(BaseModel):
    """Node representing an OKF concept, source file, or external reference."""

    id: str = Field(
        ..., description="Unique URI identifier (e.g. 'concept:okf/architectures/...')"
    )
    label: str = Field(..., description="Display title")
    file_type: NodeType = Field(
        ..., description="okf_concept | okf_index | source_code | legacy_doc"
    )
    domain: OKFConceptType | None = Field(
        None, description="architecture | adr | runbook | etc."
    )
    source_file: str = Field(..., description="Relative filesystem path")
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GraphEdge(BaseModel):
    """Directional or associative relationship between two nodes."""

    source: str = Field(..., description="Source node ID")
    target: str = Field(..., description="Target node ID")
    relation: RelationType = Field(
        ..., description="depends_on | implements | related_to | etc."
    )
    confidence: ConfidenceLevel = Field(
        ConfidenceLevel.EXTRACTED, description="EXTRACTED | INFERRED"
    )
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeGraph(BaseModel):
    """Complete in-memory knowledge graph representation."""

    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
```

Source, canonical-resource, forward relationship, and inline-reference edges
retain the author-written reference in `metadata.raw_target` alongside the
normalized graph target. Consumers such as freshness validation use that
lexical form to apply repository-boundary rules without allowing symlink
resolution to erase the original reference context.

## Export Formats

The `ge-okf graph` command exports knowledge graphs across multiple formats. By
default it writes them to `okf/`, where git ignores them and they are never
committed. The shared git hooks rebuild them in the background after every pull, merge, checkout, commit, `git am` patch and rebase (`.githooks/okf-graph-refresh`), so each checkout's copy follows its notes. Each export is written to a fresh file and renamed into place, so a symlink planted at an output path is replaced rather than followed; `export_all` also refuses to write when the output directory itself is a symlink, closing the gap between the hooks' own check and the background write.

1. **JSON (`graph.json`)**: Full nested representation containing nodes, edges, graph metrics, and degree centralities.
2. **JSONL (`graph.jsonl`)**: Line-delimited stream of node and edge records, serialized and written one record at a time so memory use stays proportional to a single record rather than the whole graph.
3. **GraphML (`graph.graphml`)**: Standard XML-based graph format compatible with Gephi, Cytoscape, and NetworkX.
4. **Markdown Report (`GRAPH_REPORT.md`)**: Human-readable graph summary detailing node counts, domain distributions, degree centralities, and topological connectivity.
