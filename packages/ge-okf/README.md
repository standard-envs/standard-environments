# ge-okf

Open Knowledge Format (OKF v0.2) and Graphify tooling package for `general-environments`.

Provides:
- `okf-v0.2` validation for Google's permissive interoperability contract.
- `ge-graph` validation for General Environments' stricter graph conventions.
- Frontmatter and Markdown AST parsing with line-accurate error reporting.
- Link integrity verification, anchor validation, and cycle detection.
- Structural Knowledge Graph extraction (Graphify-compatible) exporting to JSON, JSONL, GraphML, and Markdown.
- Deterministic freshness, expiration, transitive staleness, and source code drift auditing.
- Dedicated CLI entry points (`ge-okf`, `okf`, and `ge okf`).

Validate portable protocol conformance independently from local graph quality:

```shell
ge-okf validate okf/ --profile okf-v0.2
ge-okf validate okf/ --profile ge-graph --strict
```

Portable checkouts may exclude an explicitly external companion tree while
retaining strict checks for repository-owned links:

```shell
ge-okf validate okf/ --profile ge-graph --strict --external-root .notes
ge-okf freshness okf/ --external-root .notes
```

The protocol profile accepts type-only concepts, unknown type strings and
extension keys, and reports broken links without rejecting the bundle. The GE
profile remains the default during the corpus migration and keeps title,
description, typed-edge, anchor, cycle, orphan, and source checks.
