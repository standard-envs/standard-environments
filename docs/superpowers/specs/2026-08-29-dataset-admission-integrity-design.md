# Dataset Admission Integrity

Status: approved in conversation on 2026-08-29

Branch: `fix/dataset-admission-integrity`

## Problem

The dataset pipeline currently trusts the catalog's `readiness` label without enough evidence.
Catalog sync blocks only the literal `blocked` state and the task-count ceiling. As a result, a
`generated` APEX-SWE dataset was published even though it had not completed the portfolio
protocol. Separately, 21,109 of 29,649 canonical tasks lack domain and 28,061 lack category.
One published trace-review dataset also exposed a source-conversion disagreement that nop/oracle
execution gates could not detect.

The existing checks answer whether Harbor can execute and grade generated bundles. They do not
answer whether the converter consumed every declared source artifact, preserved the intended
fields, produced product-ready metadata, or published the bytes that were reviewed. A runnable
label must become the result of stored evidence rather than an unchecked assertion.

## Goals

1. Admit only `runnable` or `benchmark-faithful` catalog entries.
2. Bind every admitted dataset to a digest-pinned conversion/admission receipt.
3. Account for every declared source artifact and relevant source field.
4. Verify source-row-to-task identity and output coverage before Temporal starts.
5. Require complete display metadata or a narrow, explicit waiver.
6. Reverify the receipt and selected dataset bytes inside the Temporal workflow.
7. Reuse the same validator to audit existing canonical publications without hiding them.
8. Return stable, actionable blocker codes instead of a generic validation failure.
9. Preserve the local catalog and progress list as runtime authority without invoking Git.

## Non-goals

- Deciding how an individual converter should transform benchmark-specific fields.
- Running an LLM as a publication gate.
- Replacing Harbor's nop, oracle, real-agent, verifier, or artifact checks.
- Rewriting or deleting existing immutable publications.
- Automatically assigning taxonomy from free-form prompt prose.
- Adding a fixed domain or category vocabulary.
- Raising the 25,000-task publication limit in this change.

## Decision

Every publishable catalog entry references an immutable `admission.json` receipt and a separate
conversion index. The receipt describes the source, conversion contract, output inventory,
metadata disposition, and stored execution evidence. The conversion index provides one source
identity to one-or-more task-output identities for the complete corpus.

Catalog sync validates the closed receipt schema and records its digest. A pure admission
validator verifies the receipt against the local source and generated dataset. Temporal's
prepare activity reruns the same validator and pins the result in the publication envelope.
No later activity rereads free-form README claims to decide whether the dataset was ready.

This design supersedes the earlier taxonomy design only at the publication boundary. Task
domain and category remain nullable in the product, but a new publication may contain a null
only when the admission receipt records an explicit waiver. Existing publications remain
visible and are reported for repair.

## Catalog contract

Catalog schema `1.1` adds a required admission reference to each publishable dataset:

```json
{
  "schema_version": "1.1",
  "datasets": [
    {
      "id": "owner/dataset",
      "readiness": "runnable",
      "admission": {
        "path": "dataset/admission.json",
        "digest": "sha256:<64 lowercase hex>"
      }
    }
  ]
}
```

The path is relative, confined below the dataset root, and must name a regular file. The digest
covers the exact receipt bytes and participates in the catalog row's mapping digest. Changing
the receipt therefore creates a new conversion identity. Byte-only parsing records
`admission_receipt:unchecked` for a schema-1.1 reference; root-aware loading removes only that
provisional marker and replaces it with the sync validator's actual findings.

Schema `1.0` remains parseable during rollout so current definitions stay visible, but every
`runnable` or `benchmark-faithful` row without a receipt gains
`admission_receipt:missing` and cannot start. `generated` gains
`catalog_readiness:generated`; `blocked` retains `catalog_readiness:blocked`. Only
`runnable` and `benchmark-faithful` can become unblocked.

Read-only evidence inventory and taxonomy repair may bypass `admission_receipt:missing` only
for schema-1.0 legacy rows. Every other blocker, including resource limits and failed receipt
validation, remains controlling for maintenance.

## Admission receipt

`admission.json` is a closed, versioned document with these sections:

- **identity**: catalog dataset ID, source ID and revision, family, manifest path, task-index
  path, and expected task count. These values must equal the catalog row.
- **source inventory**: every upstream file the dataset card, source manifest, or converter
  declares, identified by catalog-relative path, media type, digest, size, and optional tabular
  row/column inventory.
- **conversion contract**: generator identity and digest plus a disposition for every relevant
  source field or member class: `instruction`, `task_file`, `grader_only`, `metadata`, or
  `omitted`. An omission requires a nonempty benchmark-specific reason.
- **conversion index**: path, digest, source identity count, and task identity count for the
  complete row/member-to-task mapping.
- **output inventory**: dataset manifest digest, task-index digest, task count, task identity
  digest, required task files, and declared environment/verifier modes.
- **product metadata**: title, summary, source publication date, domain, and category. Domain,
  category, and source date use either a value with its evidence path, evidence digest, and
  `utf8_exact` match mode or an explicit waiver with a reason. The declared value's exact UTF-8
  bytes must occur in the digest-pinned evidence bytes. Title and summary cannot be waived.
- **execution evidence**: full-corpus nop/oracle evidence and three to ten retained real-agent
  diagnostics spanning every declared environment subtype. Each reference carries a stable
  logical path and content digest.
- **decision**: `pass` or `blocked`, with stable blocker codes. A blocked receipt remains useful
  portfolio evidence but can never authorize publication.

Absolute paths, timestamps that change on regeneration, credentials, and mutable job-directory
names are excluded from receipt identity. Logical paths and content digests provide replay-safe
evidence.

## Conversion index

The conversion index is deterministic JSON Lines sorted by source identity and task ID. Each row
contains:

- a stable source row/member key;
- a digest of the source values covered by the conversion contract;
- the generated source task ID and Harbor task name;
- the generated instruction digest;
- a task-tree digest over the canonical, path-sorted list of every relative regular-file path
  and file digest;
- the logical paths and digests of extracted task files;
- the logical paths and digests of grader-only material.

The validator requires complete source identity coverage, unique task identities, and exact
agreement with the task manifest and task index. A source field declared as `task_file` must
produce the declared file for every applicable task. A field declared as `instruction` must be
covered by the row digest and the generated instruction digest. This does not judge the prose
quality of an arbitrary transformation; it proves that the converter explicitly accounted for
the input and that the reviewed output is the output being published.

## Validation flow

### Catalog sync

For every entry, sync performs cheap deterministic checks:

1. classify readiness and add a blocker for every non-publishable state;
2. resolve and hash the admission receipt without following links;
3. validate its closed schema and identity against the catalog row;
4. persist admission path, digest, decision, and blocker codes on the pipeline definition;
5. include the receipt digest in the mapping and conversion identities.

Sync keeps invalid or incomplete rows in the registry with blockers. One bad dataset does not
erase other definitions from the progress list.

### Start and Temporal prepare

`start_run` refuses any definition with blockers. Temporal prepare then runs the full validator
against the selected local tree:

1. rehash the receipt and referenced evidence;
2. verify source artifact digests and declared tabular shape;
3. verify conversion-contract coverage and conversion-index cardinality;
4. verify the task manifest, task index, task-directory tree digests, and required files;
5. require title and summary and resolve domain/category/date values or waivers;
6. verify nop/oracle and retained real-agent evidence against the declared task inventory;
7. emit a canonical admission report into the curation envelope.

The activity fails before curation with a typed blocker if any byte or invariant differs from
the synced definition. Curation continues to enforce no-follow reads, mutation detection,
content hashing, and canonical bundle construction. Publication consumes only the retained
envelope.

### Canonical publication

The publisher projects resolved domain and category values into every task. Dataset defaults
may populate tasks that have no task-specific value. A waiver preserves null without inventing
`Uncategorized`. The retained admission report and receipt digest become publication evidence;
they do not mutate Harbor's task digest.

## Existing-publication audit

`ge-ingest dataset-admission-audit` runs the same validator in read-only mode. It supports a
single dataset or the full active catalog and writes a machine-readable report containing:

- catalog, receipt, local-output, canonical-publication, and run-evidence identities;
- missing or mismatched task counts and digests;
- source conversion coverage failures;
- missing metadata and waiver status;
- nop/oracle/real-agent evidence coverage;
- exact repair blocker codes and evidence paths.

When a canonical publication exists, the audit compares membership, task archive digests, and
promoted metadata to the receipt and local catalog. It never changes visibility, deletes rows,
rewrites bundles, or updates task metadata. Repair remains an explicit follow-up operation.

The first reconciliation freezes the current 68-entry runnable ledger, distinguishes the one
over-limit dataset, and reports the mistakenly published generated dataset separately. It then
reconciles catalog entries, successful pipeline runs, canonical publications, membership/task
counts, retained user runs, paired analyses, and artifact snapshots.

## Blocker codes

Codes are stable strings suitable for the database, CLI, Temporal history, and reports:

- `catalog_readiness:generated`
- `catalog_readiness:blocked`
- `admission_receipt:missing`
- `admission_receipt:digest_mismatch`
- `admission_receipt:identity_mismatch`
- `source_inventory:missing`
- `source_inventory:digest_mismatch`
- `source_inventory:shape_mismatch`
- `conversion_contract:unaccounted_field`
- `conversion_index:coverage_mismatch`
- `output_inventory:task_count_mismatch`
- `output_inventory:required_file_missing`
- `metadata:title_missing`
- `metadata:summary_missing`
- `metadata:domain_missing`
- `metadata:category_missing`
- `metadata:source_date_missing`
- `execution_evidence:nop_incomplete`
- `execution_evidence:oracle_incomplete`
- `execution_evidence:real_agent_incomplete`

Reports may include detail, but control flow and tests depend only on the stable code.

## Data model and interfaces

`dataset_pipeline_definitions` gains nullable `admission_path`, `admission_digest`, and
`admission_decision` columns. They are nullable only for historical/schema-1.0 visibility; a
definition cannot start without a passing receipt. Existing `blocked_reasons` carries all typed
failures, so no parallel status registry is introduced.

The engine-agnostic `DatasetPipelineDefinition` carries the same optional receipt identity.
Temporal activity inputs continue to use the definition ID and reload the persisted definition,
which prevents callers from bypassing admission with an unpersisted object.

The API/CLI definition read model exposes receipt identity and blockers. No public task or run
schema changes are required. The audit command is read-only by default and has no apply mode in
this branch.

## Failure and retry behavior

- A missing or invalid receipt blocks only its dataset and remains visible.
- A non-publishable readiness state always blocks, even if a passing receipt exists.
- A receipt changed after sync fails Temporal prepare; the workflow never publishes mixed
  evidence.
- A source or task byte changed after receipt generation fails by digest.
- An unaccounted source field or missing extracted task file fails admission.
- Missing metadata fails unless the receipt records an allowed explicit waiver.
- Nop/oracle success without source-conversion evidence cannot authorize publication.
- Replaying the same passing receipt and bytes remains idempotent.
- Existing publications remain readable when their current audit fails.

## Verification

The implementation must prove:

1. `generated` and `blocked` definitions cannot start.
2. schema-1.0 runnable entries without receipts remain visible but blocked.
3. a valid schema-1.1 receipt produces an unblocked definition.
4. changing the receipt changes the mapping/conversion identity.
5. missing, malformed, symlinked, out-of-root, or digest-mismatched receipts fail closed.
6. declared source files and tabular fields must be fully accounted for.
7. conversion-index source/task cardinality and identities match generated outputs.
8. missing required task files fail before curation.
9. title and summary are mandatory; domain/category/date require a value or explicit waiver.
10. incomplete nop, oracle, or real-agent evidence fails admission.
11. Temporal prepare detects receipt, evidence, source, or output mutation after sync.
12. a passing dataset completes curation, publication, verification, and replay unchanged.
13. the audit command performs no database or filesystem writes beyond its requested report.
14. auditing an existing bad publication does not change visibility, membership, or digests.
15. the reconciler accounts for all 68 frozen runnable entries and separately reports generated
    and blocked entries.
16. catalog sync, admission validation, audit, and Temporal activities execute zero Git
    subprocesses.
17. migration upgrade/downgrade and the one-head invariant pass.

## Rollout

1. Ship the immediate readiness fix so `generated` can no longer start.
2. Add schema-1.1 receipt parsing, persistence, blocker reporting, and the read-only validator.
3. Add Temporal prepare revalidation and retained admission evidence.
4. Run the audit against all current publications and the five ordinary unpublished datasets.
5. Generate receipts in the local dataset workspace; converter owners fix source-mapping or
   metadata blockers there rather than in this repository.
6. Resume alphabetical publication only for passing receipts.
7. Reconcile the frozen 68-entry ledger, canonical memberships, run/analysis pairs, and
   artifacts. AbstentionBench remains an explicit capacity blocker until its separate limit
   decision is made.
8. Repair existing metadata projections from reviewed evidence without hiding or overwriting
   immutable publications.

## Branch boundaries

This branch owns catalog/admission schemas, typed blockers, receipt persistence, the pure
validator, Temporal prepare integration, the read-only audit CLI, tests, and operator docs. It
does not edit local benchmark conversions, source mirrors, generated Harbor task trees, or the
25,000-task resource limit. Dataset-specific agents produce or correct admission receipts in
the local portfolio workspace.
