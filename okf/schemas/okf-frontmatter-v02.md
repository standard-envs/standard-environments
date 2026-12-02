---
type: schema
title: "Schema: OKF v0.2 YAML Frontmatter Specification"
description: "Google OKF v0.2 interoperability fields plus the separate Standard Environments graph validation profile."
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
  at: "2026-10-04T18:48:48Z"
verified:
  by: "claude/okf-expiry-warns"
  at: "2026-10-04T18:48:48Z"
  details: "Expiry warns (2026-10-04): attestation only, and the note's clock moves because its resource models.py changed. The change is one condition in FreshnessReport.overall_status; no frontmatter field, type or validation rule changed, and this note makes no statement about freshness severity or status. Earlier: OKF sweep (2026-10-02): type unknown-value rule scoped to the ge-graph profile (VAL-S02), status list extended with superseded and archived, and the coverage-check CI claim now names the pre-push gate and the dispatch-only lint job."
  method: "Expiry warns (2026-10-04): read the models.py diff and searched this note for freshness, severity, overall_status and expiry: the only stale_after mentions are this note's own field and the field template, and neither describes what a passed date does. No other passage re-read. Earlier: OKF sweep (2026-10-02): read the field template and coverage-check passages against validator.py (VAL-S02, VAL-S07 branch), models.py OKFStatus and ci.yml triggers. Earlier: automated-schema-check"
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
required field. Standard Environments adds a separate graph quality profile; its
extra requirements are not part of Google's portability contract.

## YAML Frontmatter Fields and Pydantic Schema

```yaml
---
# ==============================================================================
# OKF v0.2 INTEROPERABILITY METADATA
# ==============================================================================
type: architecture               # Required open string; the ge-graph profile flags unknown values (VAL-S02)
title: "Architecture Document"   # Recommended
description: "One-sentence summary." # Recommended

# ==============================================================================
# OPTIONAL METADATA & TAXONOMY
# ==============================================================================
resource: "packages/core/...py"  # Optional: Canonical source code or schema file
timestamp: "2026-08-30T12:00:00Z" # Optional: creation or primary modification time (VAL-S05)
tags:                            # Optional list of domain and indexing keywords
  - tag1
  - tag2

# ==============================================================================
# TRUST SIGNALS & PROVENANCE (VAL-S06, VAL-S07)
# ==============================================================================
status: stable                   # draft | stable | deprecated | superseded | archived (ge-graph, VAL-S07)
sources:
  - id: implementation
    resource: packages/core/example.py
covers:                         # GE extension: governed source paths or globs
  - packages/core/src/**/*.py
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
normalizes to a one-element list. A GE PR may record a stamp in its own file under
`okf/attestations/` instead of in the note's `verified` (see OKF Integrity and
Maintenance); the note's frontmatter is untouched. Every timestamp-valued v0.2 field that
`VAL-S06` lists uses an ISO 8601 datetime with an explicit UTC offset; the top-level `timestamp`
is the exception and may be a plain date (`VAL-S05`). `index.md` and `log.md` are reserved
files and follow their own structures.

`resource` and local `sources[].resource` entries establish exact source
coverage; glob metacharacters in those paths remain literal. The GE-only
`covers` extension adds repository-relative glob coverage for a concept whose
boundary spans multiple files. A retired note (deprecated, superseded or archived)
establishes no coverage through any of the three. Absolute paths, parent traversal, URLs, empty
entries, and backslashes are rejected by the impact gate.
Use an explicit `./` prefix when a local path's first segment contains `:` so it
is not interpreted as a URI. OKF concept files may themselves be governed
sources; changing one then requires its separate covering concept to change.
Unmapped files remain outside deterministic coverage and are reported rather
than silently treated as governed. Portable `okf-v0.2` parsing preserves
`covers` without imposing a shape because it is an extension; the `ge-graph`
profile and the impact gate require it to be a list of non-empty strings.

## Validation Profiles

`okf-v0.2` rejects only violations of the portable conformance floor:

- **`VAL-S01`**: YAML syntax parsing and structure verification.
- **`VAL-S02`**: Non-empty `type` string.
- **`VAL-I01` / `VAL-L01`**: Reserved index and log structures.

Malformed optional families remain consumable and are surfaced as guidance:

- **`VAL-S05`**: The `timestamp` field (creation or primary modification time) must parse as an
  ISO 8601 date or datetime.
- **`VAL-S06`**: `stale_after`, `generated.at`, `verified[].at`, `usage_window.from`/`to`,
  `sources[].last_modified` and `sources[].usage_window.from`/`to` must be ISO 8601 datetimes
  with an offset; the top-level `timestamp` is not among them, so a plain date passes.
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
- **`LNK-007`**: Git-ignored target check. A `resource` pointer, a frontmatter target that LNK-001 checks (`related`, `depends_on`, `implements`, `supersedes`, `sources`, `superseded_by`, and an attested computation's `computation`, `executor` and `attester` resources), or an inline link target that names a path `git check-ignore` reports as ignored is an error, whether or not the file exists locally, because other checkouts cannot resolve it. Inline links in a reserved `index.md` or `log.md` are judged the same way; under `okf-v0.2` every link-integrity item, this one included, is reported as a warning. The judged spelling is the one the resolver reads: a top-level `resource` is judged at the repository root, as freshness reads it, and a missing target at its first spelling inside the repository. A path that runs through in-repository symlinks is judged at each symlink's own spelling, following every link's target in turn until the chain ends or a link comes back inside its own expansion, since other checkouts may lack any one of them. A link met again on another path reuses the place its first expansion ended, so an alias after it is still judged and each link is read once. It is also judged at the place it really names when that place is inside the repository, so a link through an ignored alias or into an ignored directory is flagged. A place git still cannot judge, such as a symlink target outside the repository, is not judged, and nothing is judged when git cannot use the repository at all. A value with a URI scheme, such as `gs://`, `https://` or `file:`, names something outside the repository and is not judged; a local path whose first segment has a colon needs a `./` prefix to be judged. The other link checks (LNK-001, LNK-002 and anchors) still run on the same target. Prose and code spans that name such paths are not checked.

## Diff-aware impact check

```bash
uv run ge-okf impact okf/ --base origin/main
```

The command compares the complete working tree with the merge base of the
selected Git revision. A changed governed source requires at least one covering
concept to change in the same diff. Coverage is evaluated in both the merge-base
and current trees, so deleting a concept or removing coverage without a changed
replacement concept cannot silently weaken governance for a changed source. A
concept move or explicit governance transfer is accepted when a newly changed
concept retains coverage for that source. The pre-push gate runs the check through
`make contracts`, and the `lint` job in `ci.yml` runs it on dispatch only. It exits `1` for missing concept updates and `2`
for invalid coverage or Git configuration.
