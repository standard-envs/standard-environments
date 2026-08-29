# ge-okf

Open Knowledge Format (OKF v0.2) and Graphify tooling package for `general-environments`.

Provides:
- Strict Pydantic v2 schema validation for OKF YAML frontmatter.
- Frontmatter and Markdown AST parsing with line-accurate error reporting.
- Link integrity verification, anchor validation, and cycle detection.
- Structural Knowledge Graph extraction (Graphify-compatible) exporting to JSON, JSONL, GraphML, and Markdown.
- Deterministic freshness, expiration, transitive staleness, and source code drift auditing.
- Dedicated CLI entry points (`ge-okf`, `okf`, and `ge okf`).
