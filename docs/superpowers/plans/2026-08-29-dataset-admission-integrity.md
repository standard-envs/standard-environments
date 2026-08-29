# Dataset Admission Integrity Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan.

**Goal:** Make dataset publication fail closed unless a digest-pinned admission receipt proves source conversion, product metadata, generated output, and execution evidence are complete.

**Architecture:** Extend catalog schema 1.1 with a receipt reference, validate that reference cheaply during catalog sync, and run a filesystem-complete validation in Temporal before curation. Persist only stable admission identity and blocker codes; retain a canonical validation report in the immutable run envelope. Reuse the validator from a read-only audit command for existing publications.

**Tech Stack:** Python 3.12, Pydantic v2, SQLAlchemy 2, Alembic, Temporal Python SDK, DuckDB for read-only Parquet shape inspection, pytest, Typer-style argparse CLI.

**Spec:** `docs/superpowers/specs/2026-08-29-dataset-admission-integrity-design.md`

## Global Constraints

- Do not invoke Git from catalog sync, admission validation, audit, or Temporal activities.
- Do not edit the local benchmark catalog, source mirrors, generated Harbor trees, or the 25,000-task limit.
- Keep schema-1.0 rows visible but block every publishable row without a passing receipt.
- Keep existing publications visible; the audit command is read-only and has no apply mode.
- Treat blocker strings as stable API/CLI/Temporal contracts; details belong in findings and reports.
- Use `apply_patch` for edits, `uv run ruff format .` before committing, and `set -o pipefail` for verification commands.
- Write the failing test before each production change and commit each coherent slice.

## Task 1: Fail Closed on Catalog Readiness and Missing Receipts

**Files:**

- Modify: `services/api/src/ge_api/services/dataset_catalog.py`
- Modify: `services/api/tests/test_dataset_catalog.py`
- Modify: `services/api/tests/test_dataset_pipelines_api.py`

- [x] Add failing catalog tests proving `generated` produces `catalog_readiness:generated`, `blocked` remains blocked, and schema 1.0 `runnable`/`benchmark-faithful` rows remain visible with `admission_receipt:missing`.
- [x] Add a failing service/API test proving `start_run` refuses a generated definition even if an old persisted row has no blocker.
- [x] Replace the one-state check with one closed readiness classifier:

```python
READINESS_BLOCKERS = {
    "blocked": "catalog_readiness:blocked",
    "generated": "catalog_readiness:generated",
}


def readiness_blocker(readiness: str) -> str | None:
    return READINESS_BLOCKERS.get(readiness)
```

- [x] Add `admission_receipt:missing` to publishable schema-1.0 rows. Do not add this second blocker to `generated` or `blocked` rows because readiness is already the controlling failure.
- [x] Harden `start_run` so only `runnable` and `benchmark-faithful` can start, independently of stored blockers.
- [x] Run:

```bash
uv run pytest -q services/api/tests/test_dataset_catalog.py services/api/tests/test_dataset_pipelines_api.py
```

- [x] Commit: `Block non-admitted dataset readiness states`

## Task 2: Define the Closed Receipt Schema and Pure Validation Result

**Files:**

- Create: `services/api/src/ge_api/services/dataset_admission.py`
- Create: `services/api/tests/test_dataset_admission.py`
- Modify: `packages/ge-core/src/ge_core/dataset_pipeline.py`
- Modify: `packages/ge-core/tests/test_dataset_pipeline.py`

- [x] Add failing core tests for optional `admission_path`, `admission_digest`, and `admission_decision`, including relative-path and digest validation.
- [x] Add those fields to `DatasetPipelineDefinition`; keep them nullable only for schema-1.0 registry visibility.
- [x] Add focused fixture builders in `test_dataset_admission.py` for one source JSONL row, one Harbor task, one conversion-index row, nop/oracle summaries, and three real-agent summaries.
- [x] Define closed Pydantic receipt models. Use discriminated value-or-waiver metadata rather than nullable free text:

```python
class MetadataValue(_ClosedModel):
    kind: Literal["value"]
    value: NonEmpty
    evidence_path: RelativePath
    evidence_digest: Digest
    match: Literal["utf8_exact"]


class MetadataWaiver(_ClosedModel):
    kind: Literal["waiver"]
    reason: NonEmpty


MetadataDisposition = Annotated[
    MetadataValue | MetadataWaiver,
    Field(discriminator="kind"),
]
```

- [x] Model receipt version `1.0` with the exact approved sections: `identity`, `source_inventory`, `conversion_contract`, `conversion_index`, `output_inventory`, `product_metadata`, `execution_evidence`, and `decision`. Forbid extra keys at every level.
- [x] Define stable, typed pure results:

```python
@dataclass(frozen=True, slots=True)
class AdmissionFinding:
    code: str
    detail: str
    evidence_path: str | None = None


@dataclass(frozen=True, slots=True)
class AdmissionReport:
    decision: Literal["pass", "blocked"]
    receipt_path: str | None
    receipt_digest: str | None
    findings: tuple[AdmissionFinding, ...]
    report_bytes: bytes
```

- [x] Implement deterministic canonical JSON serialization for `report_bytes`: sorted keys, compact separators, UTF-8, and one trailing newline. Never include host paths or current timestamps.
- [x] Add unit tests for closed-schema rejection, invalid path/digest formats, mandatory title/summary, value-or-waiver domain/category/source date, and blocked receipt decisions.
- [x] Run:

```bash
uv run pytest -q packages/ge-core/tests/test_dataset_pipeline.py services/api/tests/test_dataset_admission.py
```

- [x] Commit: `Define dataset admission receipt contract`

## Task 3: Implement Cheap and Full Filesystem Validation

**Files:**

- Modify: `services/api/src/ge_api/services/dataset_admission.py`
- Modify: `services/api/tests/test_dataset_admission.py`

- [x] Add failing sync-mode tests for missing, malformed, symlinked, out-of-root, non-regular, and digest-mismatched receipts.
- [x] Implement `_confined_regular_file(root, logical_path)` using `lstat`, rejecting every symlink component and requiring the resolved candidate to remain under `root`.
- [x] Implement `validate_dataset_admission(catalog_root, definition, *, mode: Literal["sync", "full"], limits=ImportLimits())`. Sync mode must hash exact receipt bytes, validate the closed schema, compare every receipt identity field with the catalog definition, and surface the receipt decision/blocker list.
- [x] Add failing full-mode tests for source digest/size drift, JSONL row/column shape drift, Parquet row/column shape drift, and unaccounted conversion-contract fields. Open DuckDB lazily and read only the referenced Parquet file.
- [x] Add failing conversion-index tests for malformed JSONL, unsorted rows, duplicate source/task identities, source-count drift, task-count drift, instruction digest mismatch, task-tree digest mismatch, task-file digest mismatch, and grader-only digest mismatch. The task-tree digest is computed from the canonical path-sorted list of every relative regular-file path and file digest.
- [x] Add failing output tests for manifest/task-index digest drift, missing task directories, task identity-set mismatch, byte drift in task configuration, verifier, test, and otherwise unreferenced files, per-task and aggregate import-limit failures, and missing required files.
- [x] Add failing evidence tests for incomplete full-corpus nop/oracle coverage, fewer than three or more than ten real-agent diagnostics, missing declared environment subtypes, evidence digest drift, and task IDs outside the admitted inventory.
- [x] Implement full validation as deterministic stages. Collect all findings in `(code, evidence_path, detail)` order rather than failing on the first file:

```python
for validator in (
    _validate_source_inventory,
    _validate_conversion_contract,
    _validate_conversion_index,
    _validate_output_inventory,
    _validate_product_metadata,
    _validate_execution_evidence,
):
    findings.extend(validator(context))
```

- [x] Enforce `ImportLimits` with the same `max_tasks`, `max_file_bytes`, `max_task_bytes`, and `max_job_bytes` meanings used by Harbor import.
- [x] Run:

```bash
uv run pytest -q services/api/tests/test_dataset_admission.py
```

- [x] Commit: `Validate dataset admission evidence`

## Task 4: Wire Schema 1.1 into Catalog Sync and Persistence

**Files:**

- Modify: `services/api/src/ge_api/services/dataset_catalog.py`
- Modify: `services/api/tests/test_dataset_catalog.py`
- Modify: `services/api/src/ge_api/services/dataset_pipelines.py`
- Modify: `services/api/tests/test_dataset_pipelines_api.py`
- Modify: `services/api/src/ge_api/db/tables/dataset_pipelines.py`
- Modify: `services/api/src/ge_api/schemas.py`
- Create: `services/api/alembic/versions/156a1b2c3d4e_add_dataset_admission_identity.py`

- [x] Add failing parser tests for schema 1.1 admission references, receipt identity in the mapping digest, and schema 1.0 compatibility.
- [x] Parse `schema_version: Literal["1.0", "1.1"]` and optional closed `{path, digest}` admission references. Reject a schema-1.1 publishable row without the reference as a per-entry blocker, not a whole-catalog failure.
- [x] Change `load_catalog_snapshot` to run sync-mode validation for each row and merge stable findings into that row's blockers. `parse_catalog_snapshot` remains byte-only for parser tests and marks references as `admission_receipt:unchecked` until a root-aware load removes only that provisional marker and replaces it with the sync report findings.
- [x] Add persistence/API tests proving admission path, digest, decision, and blockers survive `replace_catalog_snapshot`, list/read APIs expose them, and stale rows deactivate without losing historical identity.
- [x] Persist `admission_path`, `admission_digest`, and `admission_decision` as nullable strings on `dataset_pipeline_definitions`; add checks limiting decision to `pass`/`blocked`.
- [x] Add the same optional fields to `DatasetPipelineDefinitionRead` and every definition conversion helper.
- [x] Create an Alembic migration from the current head `155b1c2d3e4f`. Before final verification, re-check the head and rebase/renumber if main advanced.
- [x] Run:

```bash
uv run pytest -q services/api/tests/test_dataset_catalog.py services/api/tests/test_dataset_pipelines_api.py
(cd services/api && uv run alembic upgrade head && uv run alembic downgrade 155b1c2d3e4f && uv run alembic upgrade head && uv run alembic heads)
```

- [x] Commit: `Persist dataset admission identity`

## Task 5: Revalidate in Temporal and Retain the Admission Report

**Files:**

- Modify: `services/orchestrator/src/ge_orchestrator/dataset_activities.py`
- Modify: `services/orchestrator/tests/test_dataset_activities.py`
- Modify: `services/orchestrator/tests/test_dataset_workflow.py`

- [x] Add failing prepare tests proving receipt, source, evidence, and output mutations after sync raise a non-retryable `ApplicationError` whose `type` is the first stable blocker code.
- [x] In `prepare`, call full-mode validation in `asyncio.to_thread` before source metadata resolution or any curation update. Keep the Temporal activity result as `int` for workflow compatibility.
- [x] Add failing curation tests proving a passing canonical `admission-report.v1.json` is written inside the temporary attempt root before atomic rename.
- [x] Change `_curate_atomically` to accept the already recomputed `AdmissionReport`, write its exact `report_bytes`, fsync it, then promote the envelope. The report must include the synced receipt digest and full validation decision.
- [x] Add a failing retry/replay test: a complete retained envelope is reusable only when its report is valid, says `pass`, and matches the definition's admission digest; otherwise raise `admission_receipt:digest_mismatch` before publication.
- [x] Preserve current cleanup behavior for partial attempts and prove an interrupted report write cannot leave an adoptable envelope.
- [x] Run:

```bash
uv run pytest -q services/orchestrator/tests/test_dataset_activities.py services/orchestrator/tests/test_dataset_workflow.py
```

- [x] Commit: `Revalidate admission before dataset publication`

## Task 6: Add the Read-Only Existing-Publication Audit

**Files:**

- Create: `services/api/src/ge_api/services/dataset_admission_audit.py`
- Create: `services/api/tests/test_dataset_admission_audit.py`
- Modify: `services/api/src/ge_api/cli.py`
- Modify: `services/api/tests/test_dataset_pipeline_cli.py`

- [ ] Add parser tests for `ge-ingest dataset-admission-audit [--dataset ID] --output PATH`; do not add an apply flag.
- [ ] Define a deterministic audit document with catalog/receipt/local-output/canonical-publication/run-evidence identities, stable findings, task counts, metadata disposition, evidence coverage, and an overall decision.
- [ ] Implement the audit service by loading the active catalog, running full validation, then querying canonical publication/membership/task rows. Compare source task IDs, membership count, archive digests, and promoted domain/category against the receipt without mutating ORM rows.
- [ ] Add service tests that snapshot visibility, membership, task digests, and metadata before and after an audit of a deliberately bad publication and assert byte-for-byte equality.
- [ ] Implement atomic requested-report output: write a sibling temporary file, fsync, and rename. That explicit output is the audit's only filesystem write.
- [ ] Add a no-Git regression guard around the CLI handler and a test proving one bad dataset does not suppress good rows in a full-catalog report.
- [ ] Run:

```bash
uv run pytest -q services/api/tests/test_dataset_admission_audit.py services/api/tests/test_dataset_pipeline_cli.py
```

- [ ] Commit: `Add read-only dataset admission audit`

## Task 7: Reconcile the Frozen Ledger and Document Operations

**Files:**

- Modify: `services/api/tests/test_dataset_admission_audit.py`
- Create: `docs/runbooks/dataset-admission.md`
- Modify: `README.md`

- [ ] Add a fixture-backed reconciliation test covering 68 frozen runnable/benchmark-faithful entries, the separately reported generated entry, the blocked entries, and the over-limit dataset. Assert every ledger row lands in exactly one outcome.
- [ ] Document receipt placement, conversion-index ordering, stable blocker interpretation, sync/start/Temporal flow, audit commands, receipt regeneration, and the rule that dataset-specific fixes happen in the local portfolio workspace.
- [ ] Include operator examples:

```bash
uv run ge-ingest dataset-pipeline-sync --catalog /home/dave/HDD14TB/datasets/harbor-datasets
uv run ge-ingest dataset-admission-audit --output /tmp/dataset-admission-audit.json
uv run ge-ingest dataset-admission-audit --dataset owner/dataset --output /tmp/owner-dataset.json
```

- [ ] Link the runbook from the repository README. Do not edit or commit `.notes`; its Obsidian cron owns that tree.
- [ ] Run:

```bash
uv run pytest -q services/api/tests/test_dataset_admission_audit.py
```

- [ ] Commit: `Document dataset admission operations`

## Task 8: Full Verification, Rebase, and Pull Request

**Files:**

- Verify all files changed above.

- [ ] Run formatting and static checks:

```bash
uv run ruff format .
set -o pipefail; uv run ruff check . 2>&1 | tee /tmp/dataset-admission-ruff.log
set -o pipefail; uv run mypy packages/ge-core/src services/api/src services/orchestrator/src 2>&1 | tee /tmp/dataset-admission-mypy.log
```

- [ ] Run focused and full test suites with captured evidence:

```bash
set -o pipefail; uv run pytest -q \
  packages/ge-core/tests/test_dataset_pipeline.py \
  services/api/tests/test_dataset_catalog.py \
  services/api/tests/test_dataset_admission.py \
  services/api/tests/test_dataset_admission_audit.py \
  services/api/tests/test_dataset_pipeline_cli.py \
  services/api/tests/test_dataset_pipelines_api.py \
  services/orchestrator/tests/test_dataset_activities.py \
  services/orchestrator/tests/test_dataset_workflow.py \
  2>&1 | tee /tmp/dataset-admission-focused-tests.log
set -o pipefail; uv run pytest -q 2>&1 | tee /tmp/dataset-admission-full-tests.log
```

- [ ] Verify migration round-trip and exactly one head against a dedicated test database, never the main database:

```bash
cd services/api
GE_API_TEST_DATABASE_URL="$GE_API_TEST_DATABASE_URL" uv run alembic upgrade head
GE_API_TEST_DATABASE_URL="$GE_API_TEST_DATABASE_URL" uv run alembic downgrade 155b1c2d3e4f
GE_API_TEST_DATABASE_URL="$GE_API_TEST_DATABASE_URL" uv run alembic upgrade head
test "$(uv run alembic heads | grep -c '(head)')" -eq 1
```

- [ ] Inspect `git diff --check`, `git status`, the complete diff from main, and confirm no local dataset or `.notes` paths are tracked.
- [ ] Fetch and rebase the branch onto current `origin/main`; resolve migration numbering if the Alembic head changed, then rerun focused tests and one-head verification.
- [ ] Commit any formatting/rebase follow-up with a value-focused message.
- [ ] Push `fix/dataset-admission-integrity`, open a PR that links the approved spec and lists verification evidence, then monitor review checks and resolve only concrete, in-scope findings.
