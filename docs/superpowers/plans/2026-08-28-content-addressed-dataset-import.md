---
okf_summary_path: okf/architectures/content-addressed-storage.md
---

> **OKF summary:** [`okf/architectures/content-addressed-storage.md`](../../../okf/architectures/content-addressed-storage.md)
> This legacy document remains the complete reference until migration is verified.

# Content-Addressed Dataset Import Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `catalog.json`, the selected local dataset tree, and its retained curation envelope the complete runtime authority for Temporal dataset publication, with no Git or converter-checkout subprocesses.

**Architecture:** Catalog sync validates and digests the exact `catalog.json` bytes once, projects each complete row into a stable catalog-adoption definition, and retains historical Git columns only as nullable database evidence. Temporal validates the selected descriptor, curates the source once with the existing descriptor-relative mutation guards, then publishes, verifies, and replays only the immutable envelope.

**Tech Stack:** Python 3.13, Pydantic, FastAPI, SQLAlchemy 2, Alembic, Temporal Python SDK, PostgreSQL, React 19, Next.js 16, TypeScript, Zod, Vitest, pytest.

**Spec:** `docs/superpowers/specs/2026-08-28-dataset-taxonomy-content-authority-design.md`

## Global Constraints

- `catalog.json` and the selected beast-local dataset directory are the runtime source of truth.
- Catalog sync and every Temporal activity issue zero Git subprocesses.
- The converter checkout is not inspected, passed, persisted, or displayed.
- Historical `catalog_commit` and `plugin_commit` values remain readable in PostgreSQL but are nullable and are not populated for new syncs.
- Host paths never enter a persisted definition, workflow input, canonical manifest, or API response.
- Curation retains descriptor-relative reads, no-follow rules, before/after file identity checks, and canonical hashing.
- No activity rereads the source tree after the curation envelope is complete.
- Exact replay returns `duplicate` with the original dataset ID.
- AgencyBench task prompts, verifier files, and rubric conversion are out of scope.

---

## File map

- `services/api/migrations/versions/20260828_0300_150_dataset_content_authority.py` — make the two historical Git columns nullable.
- `services/api/src/ge_api/db/tables/dataset_pipelines.py` — reflect nullable historical evidence.
- `packages/ge-core/src/ge_core/dataset_pipeline.py` — define the stable catalog-adoption adapter identity.
- `services/api/src/ge_api/services/dataset_catalog.py` — read and validate `catalog.json` once without subprocesses.
- `services/api/src/ge_api/services/dataset_pipelines.py` — persist digests and stable adoption identity without Git values.
- `services/api/src/ge_api/settings.py` — remove converter-checkout configuration.
- `services/api/src/ge_api/routers/dataset_pipelines.py` — expose digest-based sync only.
- `services/api/src/ge_api/cli.py` — remove `--converter` and commit output.
- `services/api/src/ge_api/schemas.py` — remove Git fields from public pipeline contracts.
- `services/orchestrator/src/ge_orchestrator/dataset_activities.py` — remove revision assertions from every activity.
- `web/src/data/dataset-pipeline-client.ts` — consume the digest-only contracts.
- `web/src/app/(app)/settings/dataset-imports.tsx` — describe and display local catalog sync without Git state.
- Corresponding test files prove each boundary before implementation.

### Task 1: Make historical pipeline Git evidence nullable

**Files:**
- Create: `services/api/migrations/versions/20260828_0300_150_dataset_content_authority.py`
- Modify: `services/api/src/ge_api/db/tables/dataset_pipelines.py:47-49`
- Modify: `services/api/tests/test_migrations.py`
- Modify: `services/api/tests/test_constraints.py`

**Interfaces:**
- Consumes: Alembic head `149a1b2c3d4e`.
- Produces: `DatasetPipelineDefinition.catalog_commit: str | None` and `plugin_commit: str | None`; both accept `NULL` for new definitions while preserving old text values.

- [ ] **Step 1: Write the failing migration/model tests**

```python
async def test_pipeline_definition_accepts_digest_only_authority(session) -> None:
    row = DatasetPipelineDefinition(
        definition_id=uuid4(),
        catalog_dataset_id="example/data",
        dataset_root="example",
        tasks_path="example/tasks",
        manifest_path="example/tasks/dataset.toml",
        source_id="example/source",
        source_revision="release-1",
        family="example",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest="sha256:" + "a" * 64,
        catalog_commit=None,
        catalog_digest="sha256:" + "b" * 64,
        plugin_commit=None,
        blocked_reasons=[],
    )
    session.add(row)
    await session.flush()
    assert row.catalog_commit is None
    assert row.plugin_commit is None
```

Add a migration assertion that downgrading to `149a1b2c3d4e` restores `NOT NULL` only after replacing null historical values with the sentinel `legacy-unavailable`, then upgrading to head restores nullability. The downgrade sentinel is evidence that the old schema could not express absence; it must never be written by the new sync path.

- [ ] **Step 2: Run the tests and verify the current model fails**

Run: `uv run pytest services/api/tests/test_constraints.py -k pipeline_definition_accepts_digest_only_authority -q`

Expected: FAIL because both ORM columns are non-nullable.

- [ ] **Step 3: Add migration 150 and update the ORM annotations**

```python
revision = "150a1b2c3d4e"
down_revision = "149a1b2c3d4e"


def upgrade() -> None:
    op.alter_column("dataset_pipeline_definitions", "catalog_commit", nullable=True)
    op.alter_column("dataset_pipeline_definitions", "plugin_commit", nullable=True)


def downgrade() -> None:
    op.execute(
        "UPDATE dataset_pipeline_definitions "
        "SET catalog_commit = COALESCE(catalog_commit, 'legacy-unavailable'), "
        "plugin_commit = COALESCE(plugin_commit, 'legacy-unavailable')"
    )
    op.alter_column("dataset_pipeline_definitions", "plugin_commit", nullable=False)
    op.alter_column("dataset_pipeline_definitions", "catalog_commit", nullable=False)
```

Change both mapped annotations to `Mapped[str | None]`. Do not drop either column.

- [ ] **Step 4: Run schema verification**

Run: `uv run pytest services/api/tests/test_constraints.py -k pipeline_definition_accepts_digest_only_authority services/api/tests/test_migrations.py -q`

Expected: PASS, including upgrade/downgrade/upgrade and model drift checks.

- [ ] **Step 5: Commit**

```bash
git add services/api/migrations/versions/20260828_0300_150_dataset_content_authority.py services/api/src/ge_api/db/tables/dataset_pipelines.py services/api/tests/test_constraints.py services/api/tests/test_migrations.py
git commit -m "refactor: make dataset pipeline git evidence historical"
```

### Task 2: Replace checkout pinning with exact catalog bytes

**Files:**
- Modify: `packages/ge-core/src/ge_core/dataset_pipeline.py:54-97`
- Modify: `services/api/src/ge_api/services/dataset_catalog.py`
- Modify: `services/api/src/ge_api/services/dataset_pipelines.py:57-106`
- Modify: `services/api/tests/test_dataset_catalog.py`
- Modify: `services/api/tests/test_dataset_pipelines_api.py`

**Interfaces:**
- Produces: `CATALOG_ADAPTER_NAME = "catalog-adoption"`, `CATALOG_ADAPTER_VERSION = "1"`.
- Produces: `parse_catalog_snapshot(raw: bytes) -> ParsedCatalogSnapshot` and `load_catalog_snapshot(catalog_root: Path) -> ParsedCatalogSnapshot`.
- Produces: `ParsedCatalogSnapshot(catalog_digest: str, entries: tuple[CatalogPipelineEntry, ...])`.
- Consumes later: `replace_catalog_snapshot()` persists `catalog_digest`, per-row `mapping_digest`, and `None` for both historical Git columns.

- [ ] **Step 1: Replace Git-oriented catalog tests with byte-authority tests**

```python
def test_catalog_load_reads_one_file_without_running_a_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "catalog"
    root.mkdir()
    raw = _catalog_bytes(
        _entry(
            dataset_id="example/data",
            manifest_path="example/tasks/dataset.toml",
            tasks_path="example/tasks",
        )
    )
    (root / "catalog.json").write_bytes(raw)

    def subprocess_forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(subprocess, "run", subprocess_forbidden)
    snapshot = load_catalog_snapshot(root)
    assert snapshot.catalog_digest == _digest(raw)
    assert snapshot.entries[0].definition.adapter_name == "catalog-adoption"
    assert snapshot.entries[0].definition.adapter_version == "1"
```

Add an assertion that changing any field in one catalog row changes only that row's `mapping_digest`, while changing unrelated rows leaves it stable.

- [ ] **Step 2: Run the focused tests and verify the old signatures fail**

Run: `uv run pytest services/api/tests/test_dataset_catalog.py services/api/tests/test_dataset_pipelines_api.py -q`

Expected: FAIL because parsing requires commit arguments and loading invokes Git twice.

- [ ] **Step 3: Implement the digest-only parser**

Use these exact identities and digest the entire validated row projection:

```python
CATALOG_ADAPTER_NAME = "catalog-adoption"
CATALOG_ADAPTER_VERSION = "1"


def _mapping_digest(dataset: _CatalogDataset) -> str:
    return _digest(
        json.dumps(
            dataset.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def parse_catalog_snapshot(raw: bytes) -> ParsedCatalogSnapshot:
    try:
        document = _CatalogDocument.model_validate_json(raw)
    except ValidationError as exc:
        raise CatalogCheckoutRefused("catalog_invalid", str(exc)) from exc
    entries = tuple(_catalog_entry(dataset) for dataset in document.datasets)
    logical_keys = [entry.definition.logical_key for entry in entries]
    if len(logical_keys) != len(set(logical_keys)):
        raise CatalogCheckoutRefused("catalog_duplicate")
    return ParsedCatalogSnapshot(catalog_digest=_digest(raw), entries=entries)


def load_catalog_snapshot(catalog_root: Path) -> ParsedCatalogSnapshot:
    try:
        raw = (catalog_root / "catalog.json").read_bytes()
    except OSError as exc:
        raise CatalogCheckoutRefused("catalog_unreadable") from exc
    return parse_catalog_snapshot(raw)
```

Extract the existing per-row definition/blocker loop into `_catalog_entry(dataset: _CatalogDataset) -> CatalogPipelineEntry`; its body keeps the current Pydantic path validation, readiness blocker, and 25,000-task blocker while using the stable adapter constants. Keep `CatalogCheckoutRefused` for stable error codes, but delete `clean_git_revision`, the `subprocess` import, commit fields on `ParsedCatalogSnapshot`, and every plugin argument. In `replace_catalog_snapshot`, persist `catalog_commit=None` and `plugin_commit=None`.

- [ ] **Step 4: Run the catalog and persistence tests**

Run: `uv run pytest services/api/tests/test_dataset_catalog.py services/api/tests/test_dataset_pipelines_api.py -q`

Expected: PASS, with no test creating a Git repository.

- [ ] **Step 5: Commit**

```bash
git add packages/ge-core/src/ge_core/dataset_pipeline.py services/api/src/ge_api/services/dataset_catalog.py services/api/src/ge_api/services/dataset_pipelines.py services/api/tests/test_dataset_catalog.py services/api/tests/test_dataset_pipelines_api.py
git commit -m "refactor: make catalog bytes the import authority"
```

### Task 3: Remove converter and commit state from operator contracts

**Files:**
- Modify: `services/api/src/ge_api/settings.py:105-116`
- Modify: `services/api/src/ge_api/schemas.py:789-850`
- Modify: `services/api/src/ge_api/routers/dataset_pipelines.py:53-79`
- Modify: `services/api/src/ge_api/cli.py:365-378,1139-1159`
- Modify: `services/api/tests/test_dataset_pipelines_api.py`
- Modify: `services/api/openapi.json`
- Modify: `web/src/data/dataset-pipeline-client.ts`
- Modify: `web/src/data/dataset-pipeline-client.test.ts`
- Modify: `web/src/data/dataset-pipeline-hooks.test.tsx`
- Modify: `web/src/app/(app)/settings/dataset-imports.tsx`
- Modify: `web/src/app/(app)/settings/dataset-imports.test.tsx`

**Interfaces:**
- Produces API sync response: `{active: int, blocked: int, catalog_digest: str}`.
- Produces definition response without `catalog_commit` or `plugin_commit`.
- Produces CLI: `ge-ingest dataset-pipeline-sync [--catalog PATH] [--as-user USER]`.
- Removes setting and environment surface `GE_API_DATASET_CONVERTER_ROOT`.

- [ ] **Step 1: Change contract tests first**

```python
assert sync.json() == {
    "active": 2,
    "blocked": 0,
    "catalog_digest": "sha256:" + "f" * 64,
}
assert "catalog_commit" not in listed.json()["items"][0]
assert "plugin_commit" not in listed.json()["items"][0]
```

```typescript
expect(await syncDatasetPipelineCatalog("dev-admin")).toEqual({
  active: 76,
  blocked: 8,
  catalogDigest: `sha256:${"b".repeat(64)}`,
});
expect(screen.getByText(/76 active · 8 blocked/)).toBeInTheDocument();
expect(screen.queryByText(/converter/i)).not.toBeInTheDocument();
```

- [ ] **Step 2: Run API and web tests to see the old fields fail**

Run: `uv run pytest services/api/tests/test_dataset_pipelines_api.py -q && cd web && pnpm test -- dataset-pipeline-client.test.ts dataset-imports.test.tsx dataset-pipeline-hooks.test.tsx`

Expected: FAIL on obsolete commit fields and the converter option.

- [ ] **Step 3: Narrow every public contract and operator surface**

Update the router call to:

```python
snapshot = await asyncio.to_thread(
    load_catalog_snapshot,
    settings.dataset_catalog_root,
)
```

Return only `active`, `blocked`, and `catalog_digest`. Remove the converter setting, CLI argument, output lines, Pydantic fields, Zod fields, TypeScript properties, fixtures, and UI copy. The sync status line becomes:

```tsx
{sync.data.active} active · {sync.data.blocked} blocked · catalog digest{" "}
{short(sync.data.catalogDigest)}
```

- [ ] **Step 4: Regenerate and verify the checked-in OpenAPI contract**

Run: `uv run python services/api/scripts/export_openapi.py`

Then run: `uv run pytest services/api/tests/test_dataset_pipelines_api.py -q && cd web && pnpm test -- dataset-pipeline-client.test.ts dataset-imports.test.tsx dataset-pipeline-hooks.test.tsx && pnpm type-check`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add services/api/src/ge_api/settings.py services/api/src/ge_api/schemas.py services/api/src/ge_api/routers/dataset_pipelines.py services/api/src/ge_api/cli.py services/api/tests/test_dataset_pipelines_api.py services/api/openapi.json web/src/data/dataset-pipeline-client.ts web/src/data/dataset-pipeline-client.test.ts web/src/data/dataset-pipeline-hooks.test.tsx web/src/app/'(app)'/settings/dataset-imports.tsx web/src/app/'(app)'/settings/dataset-imports.test.tsx
git commit -m "refactor: remove git state from dataset import controls"
```

### Task 4: Remove revision checks from every Temporal activity

**Files:**
- Modify: `services/orchestrator/src/ge_orchestrator/dataset_activities.py:24-32,228-329`
- Modify: `services/orchestrator/tests/test_dataset_activities.py`
- Verify: `services/api/tests/test_harbor_dataset_curate.py`
- Verify: `services/orchestrator/tests/test_dataset_workflow.py`

**Interfaces:**
- Preserves activity names and workflow order exactly.
- `prepare()` validates descriptor membership and resolves source metadata.
- `convert()` records the definition's already-validated inventory count.
- `curate()` reads the source only when no completed envelope exists; retries reuse the envelope.

- [ ] **Step 1: Make Git subprocesses fail every activity test**

```python
@pytest.fixture(autouse=True)
def forbid_git_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run

    def guarded_run(command: object, *args: object, **kwargs: object):
        if isinstance(command, (list, tuple)) and command and command[0] == "git":
            raise AssertionError(f"dataset activity invoked Git: {command}")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
```

Exercise this fixture through the existing prepare, completed-envelope curate, fresh curate, publish, verify, replay, cleanup, failure, and cancellation tests. Replace `test_curate_rechecks_checkout_before_reusing_a_complete_envelope` with a test that makes the source root unreadable after writing a complete envelope, calls `curate()`, and asserts the envelope's manifest digest is returned.

- [ ] **Step 2: Run the focused suite and confirm revision hooks are still required**

Run: `uv run pytest services/orchestrator/tests/test_dataset_activities.py services/orchestrator/tests/test_dataset_workflow.py -q`

Expected: FAIL because `_assert_revisions` calls Git and the old reuse test expects checkout drift.

- [ ] **Step 3: Delete revision authority and keep curation authority**

Delete the `CatalogCheckoutRefused`/`clean_git_revision` import, `_assert_revisions`, and every call to it. Implement convert as:

```python
@activity.defn(name="dataset_convert")
async def convert(self, request: DatasetWorkflowInput) -> int:
    context = await self._context(request)
    await self._update(request.run_id, stage="convert")
    return context.definition.task_count
```

Do not weaken `_curate_atomically`, `_contained`, curator no-follow behavior, mutation checks, envelope digest reconciliation, publication verification, or duplicate replay.

- [ ] **Step 4: Run mutation, replay, activity, and workflow coverage**

Run: `uv run pytest services/orchestrator/tests/test_dataset_activities.py services/orchestrator/tests/test_dataset_workflow.py services/api/tests/test_harbor_dataset_curate.py -q`

Expected: PASS, including member replacement/refusal tests and completed-envelope reuse.

- [ ] **Step 5: Commit**

```bash
git add services/orchestrator/src/ge_orchestrator/dataset_activities.py services/orchestrator/tests/test_dataset_activities.py
git commit -m "fix: remove git subprocesses from temporal dataset imports"
```

### Task 5: Verify the branch and update the local Temporal knowledge runbook

**Files:**
- Modify locally, do not stage in this repository: `.notes/vision/knowledge/temporal/README.md`

**Interfaces:**
- Consumes: Tasks 1-4.
- Produces: a verified digest-only sync/import recipe and one successful retained Temporal run.

- [ ] **Step 1: Run the repository gates**

Run: `make contracts check-py`

Run: `cd web && pnpm test && pnpm type-check && pnpm lint`

Expected: all commands exit 0 and `cd services/api && uv run alembic heads` prints exactly `150a1b2c3d4e (head)` until the taxonomy plan adds the next migration.

- [ ] **Step 2: Migrate, start Temporal, and start the worker**

Use the environment values already documented in `.notes/vision/knowledge/temporal/README.md`, then run:

```bash
cd /home/dave/Projects/general-environments/services/api
uv run alembic upgrade head

cd /home/dave/Projects/general-environments
./scripts/temporal-dev.sh
```

In a second shell:

```bash
cd /home/dave/Projects/general-environments
uv run ge-orchestrator
```

- [ ] **Step 3: Sync without converter or Git arguments**

```bash
cd /home/dave/Projects/general-environments
uv run ge-ingest dataset-pipeline-sync \
  --catalog /home/dave/HDD14TB/datasets/harbor-datasets \
  --as-user dev-admin
uv run ge-ingest dataset-pipeline-list --as-user dev-admin
```

Expected: sync prints active/blocked totals and one catalog digest; it prints no commit or converter value.

- [ ] **Step 4: Publish Digital Hospital as the small runnable proof**

The local progress list marks `yatin-superintelligence/digital-hospital` runnable with 9 tasks at `digital-hospital/tasks/dataset.toml`. Start its deterministic definition once and capture the printed `run_id`:

```bash
DIGITAL_HOSPITAL_RUN_OUTPUT="$(uv run ge-ingest dataset-pipeline-start \
  b86af699-69bb-5f44-b4a0-e248a182f9f4 \
  --as-user dev-admin)"
printf '%s\n' "$DIGITAL_HOSPITAL_RUN_OUTPUT"
GE_DIGITAL_HOSPITAL_RUN_ID="$(printf '%s\n' "$DIGITAL_HOSPITAL_RUN_OUTPUT" | sed -n 's/^run_id=//p')"
test -n "$GE_DIGITAL_HOSPITAL_RUN_ID"
```

Verify with a read-only SQL query:

```bash
psql "${GE_API_DATABASE_URL/+asyncpg/}" \
  -v run_id="$GE_DIGITAL_HOSPITAL_RUN_ID" \
  -c "SELECT status, stage, task_total, failure_total, replay_verified,
             publication_dataset_id, manifest_digest
      FROM dataset_pipeline_runs
      WHERE run_id = :'run_id'::uuid"
```

Expected: `succeeded`, `complete`, `failure_total = 0`, `replay_verified = true`, and non-null publication and manifest IDs. Confirm the retained envelope exists with `test -d "/home/dave/HDD14TB/envelopes/$GE_DIGITAL_HOSPITAL_RUN_ID"`.

- [ ] **Step 5: Rewrite the knowledge README around content authority**

Update `.notes/vision/knowledge/temporal/README.md` so its prerequisite, preflight, configuration, sync command, failure table, and primary-source sections state:

```text
catalog.json bytes + selected local dataset tree
  -> digest-only catalog sync
  -> prepare -> convert/adopt -> curate once
  -> publish -> verify -> duplicate replay -> retained envelope
```

Remove every instruction to run `git status`, `git rev-parse`, pass `--converter`, export `GE_API_DATASET_CONVERTER_ROOT`, or resolve `checkout_dirty`/`checkout_revision_drift`. Add the successful run IDs and measurements from Step 4. Leave `.notes` unstaged for the user-owned notes checkout.

- [ ] **Step 6: Commit any test-only correction discovered by the live run**

If the live verification required a repository change, add only the exact repository files involved and commit them with a message describing the corrected invariant. Do not stage `.gitignore`, `.notes`, the local dataset tree, envelopes, credentials, or generated run artifacts. If no repository correction was required, this step makes no commit.
