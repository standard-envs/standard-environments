---
type: schema
title: "Schema: Graphify Structural Knowledge Graph Specification"
description: "Formal data models for GraphNode, GraphEdge, KnowledgeGraph, and multi-format exporters (JSON, JSONL, GraphML, HTML)."
resource: "packages/ge-okf/src/ge_okf/graph.py"
tags:
  - schema
  - graphify
  - knowledge-graph
  - graphml
  - jsonl
  - html
  - network-analysis
status: stable
sources:
  - resource: "packages/ge-okf/src/ge_okf/models.py"
  - resource: "packages/ge-okf/src/ge_okf/graph.py"
  - resource: "packages/ge-okf/src/ge_okf/graph_viewer.html"
  - resource: "packages/ge-okf/src/ge_okf/cli.py"
generated:
  by: "process:okf-protocol-sync"
  at: "2026-10-12T13:00:00Z"
verified:
  by: "claude/okf-dependency-only"
  at: "2026-10-12T13:00:00Z"
  details: "Trust tier (2026-10-12): the node-field passage now says how trust_tier is derived, and that an unknown or fail verified entry confirms nothing. Earlier: Review fixes (2026-10-03): the HTML entry says search covers nested strings and that the panels stack in a narrow window. HTML export (2026-10-03): the Export Formats section gains the HTML viewer page, says it is opt-in and outside --format all, names the ignored okf/graph.html and the committed okf/diagrams/graph.html, and says the formats are rows of GRAPH_EXPORTS."
  method: "Read the new paragraph against graph.py (the trust-tier branch and _claims_a_check): deprecated, then human_reviewed or machine_confirmed for pass and warning entries, else unverified. Only that paragraph was re-read. Earlier: Viewer comment cleanup (2026-10-09): removed the audit-history comment and repeated DOM guarantee from graph_viewer.html; the existing text-only invariant and executable JavaScript remain unchanged. Regenerated tracked HTML from the template. Scope is template comments and export parity; no other passage is re-verified. Earlier: Aikido DOM finding (2026-10-05): read only the added text-insertion sentence against graph_viewer.html el, $ and renderDetails; the jsdom regression renders hostile labels, metadata and relations as literal text without img or script nodes on baseline and current source. Rendering behavior is unchanged; no whole-note verification is attested. Earlier: Review fixes (2026-10-03): read the two added sentences against graph_viewer.html (searchText, the max-width 900px rule); test_graph_viewer_search_indexes_strings_nested_in_a_record and test_graph_viewer_stacks_its_panels_in_a_narrow_window red then green; the regenerated okf/diagrams/graph.html opened from disk offline at 500 px wide showed a 500 px canvas and 3 matches for process:okf-protocol-sync. HTML export (2026-10-03): read the Export Formats section against graph.py (GRAPH_EXPORTS, export_all, _jsonl_records, _html_safe, _default_hidden_domains, export_html), cli.py graph_cmd, graph_viewer.html (data block parsing, layout, search, details panel, filters) and .gitignore; opened a generated page from disk in headless Chrome 154 and walked click, drag, wheel, search and both filters in Chrome over localhost with one network request (the page itself). test_export_all_writes_html_only_when_asked, test_graph_export_html_embeds_every_node_and_edge_exactly_once, test_graph_export_html_escapes_text_that_would_close_the_data_block, test_graph_export_html_hides_domains_that_hold_no_note_by_default, test_cli_graph_export_html and test_okf_graph_exports_are_ignored_not_committed red then green. Earlier: OKF sweep (2026-10-02): read the data model passage against packages/ge-okf/src/ge_okf/models.py (RelationType, ConfidenceLevel, NodeType, GraphNode, GraphEdge, KnowledgeGraphMetadata, KnowledgeGraph). Earlier: Output-dir symlink and git-am coverage (2026-09-30): the export section now says export_all refuses an output directory that is itself a symlink (closing the gap between the hooks' check and the background write) and that the JSONL exporter writes one record at a time instead of building the whole file in memory; also names `git am` alongside pull/merge/checkout/commit/rebase, since post-commit does not run for git am and the hooks now add post-applypatch. Re-read against graph.py export_all, graph.py export_jsonl/_write_output and .githooks/post-applypatch. test_export_all_refuses_a_symlinked_output_directory and test_write_output_streams_an_iterable_of_chunks_instead_of_one_string red then green. Earlier: Symlinked outputs (2026-09-30): the export section says each file is written fresh and renamed into place, so a symlink at an output path is replaced, not followed, and the hooks skip a symlinked okf/; re-read against graph.py _write_output and .githooks/okf-graph-refresh. Earlier: Graph auto-refresh (2026-09-30): the export section says the shared hooks rebuild the ignored exports after a pull, merge, checkout or rebase. Earlier: Graph exports ignored (2026-09-30): the Export Formats section now says the four files land in okf/ by default and are git-ignored, generated locally and never committed; re-read against cli.py graph_cmd defaults, graph.py export paths and .gitignore. Earlier: PR346 nested-worktree normalization plus PR348 deterministic graph regeneration, package tests, freshness, impact, and strict validation"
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

The `ge-okf` graph extraction engine is an optional Standard Environments
enhancement over OKF v0.2. Canonical relationships remain untyped Markdown
links; this profile additionally converts typed GE frontmatter relations into a
rich topological graph. The core entities are defined in
`packages/ge-okf/src/ge_okf/models.py`.

One extraction timestamp is shared by graph metadata and node construction.
Concepts whose `stale_after` precedes that timestamp serialize with
`is_stale: true` consistently in JSON, JSONL, GraphML, the HTML page, and the Markdown report.

`GraphNode` carries these fields:

- `id`: the canonical ID, the concept's path relative to the repository (for example `okf/adrs/0001.md`).
- `label`, `concept_type`, `domain` (default `root`), `source_file`, `status`, `description`, `resource` and `tags`.
- `file_type`: a `NodeType` of `okf_concept`, `okf_index`, `source_code`, `legacy_doc`, `external_url` or `unresolved_reference`.
- `timestamp`, `stale_after`, `is_stale` and `trust_tier`, plus a free-form `metadata` dict.

`trust_tier` is `deprecated` for a note whose status is deprecated, superseded or archived; otherwise `human_reviewed` or `machine_confirmed` when a `verified` entry or an attestation record naming the note (`okf/attestations/*.yaml`) has status `pass` or `warning` (`human_reviewed` when its `by` starts `human:` or its `method` starts `manual-`), and `unverified` when it has none, since an `unknown` or `fail` entry confirms nothing. A note's `timestamp` is its own or its latest attestation record's, whichever is later.

`GraphEdge` carries `source` and `target` node IDs, a `relation` (`RelationType`: `depends_on`, `references`, `implements`, `supersedes`, `sources_from`, `contains`, `related_to`, `implements_resource` or `aimed_at`), a `confidence` (`EXTRACTED`, `INFERRED` or `AMBIGUOUS`) with its numeric `confidence_score`, `provenance`, `weight` and `metadata`.

`KnowledgeGraph` holds a `graph` block (`KnowledgeGraphMetadata`: name, version, `extracted_at`, `root_path`, node and edge counts, density, `is_dag`, connected-component count and domains), the `nodes` and `edges` lists, and a `metadata` dict.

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
5. **HTML (`graph.html`)**: One self-contained page that opens from disk with no network access. `export_html` copies `graph_viewer.html` and streams records into its data block, one JSON record per line: first a `view` record naming the domains that start hidden, then the same records the JSONL export writes. It writes `<`, `>` and `&` as JSON unicode escapes, so note text cannot end the block. It writes nothing else from the graph into the page's markup. The page lays the graph out itself. A reader can pan, zoom, search every string in a record (nested fields such as `metadata.generated.by` included), click a node to see every field of its record with its incoming and outgoing edges, and filter by domain and by relation. The filters, colours and details rows come from the values in the data. A domain that holds no OKF note (source files, legacy docs, external URLs) starts hidden. In a window narrower than 900 px the two side panels stack above and below the graph.

The viewer assigns graph strings through `textContent` and native DOM insertion; record strings are not parsed as HTML.

`--format html` has to be named. `--format all` and the git hooks write only the first four files. `okf/graph.html` is git-ignored like them. A dated copy is committed at [`okf/diagrams/graph.html`](../diagrams/graph.html). Its header shows the extraction date, and `uv run ge-okf graph okf/ -o okf/diagrams --format html` refreshes it by hand.

`ge-okf graph` also adds the code layer (`surface.py`): a node for every importable source file and every test file, in the `codebase` and `tests` domains the viewer starts hidden, and an `aimed_at` edge from each test to the files it is aimed at, read from `scripts/surface_map.py` in the checkout that holds the git hook: the root checkout when `core.hooksPath` is absolute (`make install-hooks`), the worktree itself when it is relative; while it loads, that `scripts/` folder is first on `sys.path` so the map's sibling `repo_scans` imports, and the path is restored afterwards, even when loading fails. A bundle outside this repository has no such script and no layer, and a copy without git metadata skips it. Other commands build the graph without it, so note impact stays about notes. `ge-okf surface <base>` draws one change as its own small graph in `okf/surface.html`, also git-ignored: the changed files, the tests chosen for each, and the tests that only pass through, counted by area.

The formats are the rows of `GRAPH_EXPORTS` in `graph.py`: key, aliases, file name, exporter, and whether `all` includes it. `export_all`, the CLI's accepted `--format` values and the ignore test all read that table.
