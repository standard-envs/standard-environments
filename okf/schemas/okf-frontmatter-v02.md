---
type: schema
title: "Schema: OKF v0.2 YAML Frontmatter Specification"
description: "Google OKF v0.2 interoperability fields plus the separate General Environments graph validation profile."
resource: "packages/ge-okf/src/ge_okf/models.py"
tags:
  - schema
  - okf-v02
  - frontmatter
  - validation-rules
  - pydantic
status: stable
sources:
  - resource: "https://github.com/GoogleCloudPlatform/open-knowledge-format/blob/ad30107c31c06aec8a7d5636e0d1058118604e6f/SPEC.md"
  - resource: "packages/ge-okf/src/ge_okf/models.py"
  - resource: "packages/ge-okf/src/ge_okf/validator.py"
generated:
  by: "process:okf-protocol-sync"
  at: "2026-08-30T12:53:00-04:00"
verified:
  by: "ge-okf/0.1.0"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29T00:00:00Z"
related:
  - "okf/schemas/graphify-knowledge-graph.md"
depends_on: []
implements: []
supersedes: []
---

# Schema: OKF v0.2 YAML Frontmatter Specification

## Specification Overview

The Open Knowledge Format version 0.2 specifies UTF-8 Markdown concepts with
YAML frontmatter. A non-empty, open-ended `type` string is the only universally
required field. General Environments adds a separate graph quality profile; its
extra requirements are not part of Google's portability contract.

## YAML Frontmatter Fields and Pydantic Schema

```yaml
---
# ==============================================================================
# OKF v0.2 INTEROPERABILITY METADATA
# ==============================================================================
type: architecture               # Required open string; unknown values are valid
title: "Architecture Document"   # Recommended
description: "One-sentence summary." # Recommended

# ==============================================================================
# OPTIONAL METADATA & TAXONOMY
# ==============================================================================
resource: "packages/core/...py"  # Optional: Canonical source code or schema file
tags:                            # Optional list of domain and indexing keywords
  - tag1
  - tag2

# ==============================================================================
# TRUST SIGNALS & PROVENANCE (VAL-S06, VAL-S07)
# ==============================================================================
status: stable                   # draft | stable | deprecated
sources:
  - id: implementation
    resource: packages/core/example.py
generated:
  by: process:documentation-sync
  at: "2026-08-30T12:31:48-04:00"
verified:                        # Trust assertion block
  by: "ge-okf/0.1.0"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29T00:00:00Z"

# ==============================================================================
# GENERAL ENVIRONMENTS GRAPH EXTENSIONS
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

Unknown types and extension keys must be preserved. A bare `verified` mapping
normalizes to a one-element list. Every timestamp-valued v0.2 field uses an ISO
8601 datetime with an explicit UTC offset. `index.md` and `log.md` are reserved
files and follow their own structures.

## Validation Profiles

`okf-v0.2` rejects only violations of the portable conformance floor:

- **`VAL-S01`**: YAML syntax parsing and structure verification.
- **`VAL-S02`**: Non-empty `type` string.
- **`VAL-I01` / `VAL-L01`**: Reserved index and log structures.

Malformed optional families remain consumable and are surfaced as guidance:

- **`VAL-S06`**: Offset-aware ISO 8601 timestamp-valued fields.
- **`VAL-S07`**: Canonical lifecycle state.
- **`VAL-S08`**: Structured provenance and list shapes.
- **`VAL-A01` / `VAL-A02`**: Attested Computation contract.

`ge-graph` additionally enforces local quality and graph integrity:

- **`VAL-S03`**: Non-empty `title` string.
- **`VAL-S04`**: Non-empty `description` string.
- **`VAL-S09`**: Document's first `# Heading` text must match frontmatter `title`.
- **`LNK-001`**: Frontmatter target existence check.
- **`LNK-002`**: Inline Markdown link target existence check.
- **`LNK-003`**: Markdown heading slug anchor validation.
- **`LNK-004`**: Orphan concept detection (warns on isolated concepts).
- **`LNK-005`**: Cycle detection in `depends_on` directed graph (must be DAG).
- **`LNK-006`**: Legacy document redirection verification.
