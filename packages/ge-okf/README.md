# ge-okf

Open Knowledge Format (OKF v0.2) and Graphify tooling package for `general-environments`.

Provides:
- `okf-v0.2` validation for Google's permissive interoperability contract.
- `ge-graph` validation for General Environments' stricter graph conventions.
- Frontmatter and Markdown AST parsing with line-accurate error reporting.
- Link integrity verification, anchor validation, and cycle detection.
- Structural Knowledge Graph extraction (Graphify-compatible) exporting to JSON, JSONL, GraphML, Markdown, and a self-contained HTML viewer page (`ge-okf graph okf/ -o <dir> --format html`, not part of `--format all`).
- Deterministic freshness, expiration, transitive staleness, and source code drift auditing.
- Dedicated CLI entry points (`ge-okf`, `okf`, and `se okf`).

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

## Attestation files

A PR records its stamps in one file of its own, so notes are not edited and nothing
conflicts: `ge-okf attest okf/path/note.md --by claude/branch --method "..."`, or with
`--dependency-only` for a note that was named but not re-read. See
`okf/architectures/knowledge-integrity.md`.
Run `ge-okf attest <note> --by <author> --method "<reason>" --status unknown
--retract-at <timestamp>` to retract one prior reread from this branch's
attestation file. Copy its exact `at` value; the CLI preserves that record's
method and time, adds the reason to `details`, and changes its status.
One invocation that names several notes gives each record the same timestamp,
so one retraction can target the whole batch.
Date-only and timezone-free `at` values mean UTC. Retraction refuses files with
comments, extra fields, or other non-CLI formatting so it cannot discard that content.
Unknown rereads remain visible but do not confirm the note or satisfy impact coverage.
`ge-okf impact` fails a dependency-only record added since `--base` for a note also
edited since `--base`. It compares `--base` with the working tree, uncommitted and untracked
files included, so the default `HEAD^` sees the last commit plus local changes, and
`--base origin/main` (as `make contracts-okf` runs it) sees the whole branch. The edit
already counts, so remove the record, then stamp a reread if you read the note; a reread
beside the record still fails.

## Critical coverage and freshness comparison

The GE policy requires mappings for evaluation outcomes, submission/run groups,
credentials, and model routing; unrelated unmapped paths remain advisory:

```bash
ge-okf impact okf/ --base origin/main --policy okf/coverage-policy.json
ge-okf freshness okf/ --no-strict --external-root .notes --base origin/main --json
```

The policy is versioned JSON with `required` glob patterns and `exclusions`
containing `pattern` and a nonempty `reason`. Exclusions waive mandatory mapping
only; they never bypass an existing covering document. Invalid or escaping policy
paths fail closed. Requirements from either revision remain enforced with that
revision's own exclusions, so adding an exemption cannot waive a merge-base
requirement in the same diff. Omitting `--policy` preserves the original impact contract.

Freshness with `--base` compares merge-base files and the working tree at one
reference time using the current checker. Its JSON contains `baseline`, `current`,
`introduced`, `resolved`, and `is_current`. Existing warnings remain visible;
new findings and all current errors fail. `--strict` (the CLI default) also fails
on existing drift, passed `stale_after` dates and impending expiration warnings; use `--no-strict` for the
warning ratchet. Without `--base`, a non-strict run fails only on errors and a strict run also fails on warnings; a passed `stale_after` date is a warning in both, and the report's `overall_status` is still `STALE`. `--summary-file <path>` appends a readable
CI summary and requires `--base`.

These checks prove structural coverage and detect drift signals, not semantic
accuracy. The [maintenance contract](../../okf/architectures/knowledge-integrity.md)
explains evidence levels and the remaining limitations.
