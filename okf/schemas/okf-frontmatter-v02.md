---
type: schema
title: "Schema: OKF v0.2 YAML Frontmatter Specification"
description: "Formal specification for OKF v0.2 YAML frontmatter fields, type validation, trust signals, and validation rules (VAL-S01..VAL-S09, LNK-001..LNK-006)."
resource: "packages/ge-okf/src/ge_okf/models.py"
tags:
  - schema
  - okf-v02
  - frontmatter
  - validation-rules
  - pydantic
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "packages/ge-okf/src/ge_okf/models.py"
  - "packages/ge-okf/src/ge_okf/validator.py"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/schemas/graphify-knowledge-graph.md"
depends_on: []
implements: []
supersedes: []
---

# Schema: OKF v0.2 YAML Frontmatter Specification

## Specification Overview

The Open Knowledge Format version 0.2 (OKF v0.2) specifies a machine-verifiable, graph-extractable YAML frontmatter block positioned at the beginning of UTF-8 Markdown documentation files.

## YAML Frontmatter Fields and Pydantic Schema

```yaml
---
# ==============================================================================
# REQUIRED CORE METADATA (VAL-S02, VAL-S03, VAL-S04)
# ==============================================================================
type: architecture               # Required: concept domain type
title: "Architecture Document"   # Required: Non-empty string matching H1 (VAL-S09)
description: "1-3 sentence summary of concept scope and purpose." # Required

# ==============================================================================
# OPTIONAL METADATA & TAXONOMY
# ==============================================================================
resource: "packages/core/...py"  # Optional: Canonical source code or schema file
tags:                            # Optional list of domain and indexing keywords
  - tag1
  - tag2
timestamp: "2026-08-29T12:00:00Z" # ISO 8601 creation/update timestamp (VAL-S05)

# ==============================================================================
# TRUST SIGNALS & PROVENANCE (VAL-S06, VAL-S07)
# ==============================================================================
status: stable                   # Lifecycle: draft | stable | deprecated | archived
sources:                         # Provenance tracking: exact legacy doc paths
  - docs/...
verified:                        # Trust assertion block
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"        # Hard expiration date for freshness checks (VAL-S06)

# ==============================================================================
# GRAPH CROSS-REFERENCES (LNK-001..LNK-006)
# ==============================================================================
related:                         # Symmetric concept relationships
  - okf/...
depends_on:                      # Directional dependency edges (must form a DAG)
  - okf/...
implements:                      # Realization of ADRs or Schemas
  - okf/...
supersedes:                      # Legacy documents superseded by this concept
  - docs/...
superseded_by: okf/...           # Replacement concept for deprecated entries
links:                           # Supplementary internal or external references
  - https://example.com/reference
---
```

## Validation Rules Catalog

- **`VAL-S01`**: YAML syntax parsing and structure verification.
- **`VAL-S02`**: Non-empty `type` string.
- **`VAL-S03`**: Non-empty `title` string.
- **`VAL-S04`**: Non-empty `description` string.
- **`VAL-S05`**: Valid ISO 8601 timestamp.
- **`VAL-S06`**: Valid ISO 8601 expiration date (`stale_after`).
- **`VAL-S07`**: Valid `status` enum (`draft`, `stable`, `deprecated`, `superseded`, `archived`).
- **`VAL-S08`**: List field sequence validation (`tags`, `sources`, `related`, `depends_on`, `implements`, `supersedes`).
- **`VAL-S09`**: Document's first `# Heading` text must match frontmatter `title`.
- **`LNK-001`**: Frontmatter target existence check.
- **`LNK-002`**: Inline Markdown link target existence check.
- **`LNK-003`**: Markdown heading slug anchor validation.
- **`LNK-004`**: Orphan concept detection (warns on isolated concepts).
- **`LNK-005`**: Cycle detection in `depends_on` directed graph (must be DAG).
- **`LNK-006`**: Legacy document redirection verification.
