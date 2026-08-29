---
okf_summary_path: okf/research/milestone-ticket-history.md
---

> **OKF summary:** [`okf/research/milestone-ticket-history.md`](../../../okf/research/milestone-ticket-history.md)
> This legacy document remains the complete reference until migration is verified.

# Historical CLI Run Ingestion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Import each accepted historical Harbor CLI trial as a normal task-specific run and attach its existing analyzer result without counting analyzer jobs as runs.

**Architecture:** Read the beast-local `catalog.json` and each selected dataset's structured `verification.json` without invoking Git, then project every accepted source trial into a deterministic one-trial `harbor_run`. Record the multi-task source job and exact artifact digests in a separate provenance row, attach the projected run to the current canonical dataset member, and project analyzer trials as `trial_analyze` jobs using the `TrialAnalysis` model already merged on `main`.

**Tech Stack:** Python 3.13, SQLAlchemy 2 async ORM, PostgreSQL, Alembic, Pydantic, Harbor result JSON, FastAPI, pytest.

**Spec:** `docs/superpowers/specs/2026-08-28-cli-historical-run-ingestion-design.md`

## Global Constraints

- One accepted source trial creates one ordinary `harbor_run`; a three-task source job creates exactly three runs.
- Every imported run is attached to its one canonical task and participates in existing task and benchmark counts.
- Analyzer projections use `trial_analyze` and never satisfy the runs query's `kind == "harbor_run"` predicate.
- The importer runs no Git command and never uses Git state as evidence.
- Candidate datasets come from validated, non-blocked `catalog.json` entries.
- Candidate jobs come from exact structured paths in `verification.json`; prose such as `newest under ...` is not executable authority.
- Source job, trial, lock digest, analyzer, and file-content digests remain auditable.
- Dry run performs no database writes; apply is atomic per dataset.
- Re-importing identical evidence creates zero rows; identity/content conflicts fail without mutation.
- Existing user-owned `.gitignore` and `.notes` changes are outside this work.
- Migration head at plan creation is `135b1c2d3e4f` on `main` commit `ec202d2`.

---

## File Structure

- `services/api/src/ge_api/db/tables/cli_job_imports.py` — immutable provenance for one projected CLI job.
- `services/api/migrations/versions/20260828_0500_153_cli_job_imports.py` — table, checks, indexes, and exact task/publication foreign keys.
- `services/api/src/ge_api/services/cli_run_artifacts.py` — pure filesystem/catalog/verification inventory and path containment.
- `services/api/src/ge_api/services/cli_run_import.py` — canonical-task resolution, deterministic projection, idempotency, and reports.
- `services/api/src/ge_api/services/results.py` — two private trusted overrides so the shared Harbor writer can record a projected job and its canonical logical task without replacing the executed lock digest.
- `services/api/src/ge_api/cli.py` — safe-by-default `cli-runs` operator command and JSON report output.
- `services/api/tests/test_cli_run_import_models.py` — database constraints and migration coverage.
- `services/api/tests/test_cli_run_artifacts.py` — read-only candidate selection, analysis pairing, and path safety.
- `services/api/tests/test_cli_run_import.py` — projection, task attribution, analysis ingestion, rollback, and replay.
- `services/api/tests/test_cli_run_import_cli.py` — command defaults, exit codes, JSON reports, and zero-Git proof.
- `services/api/tests/test_cli_run_import_api.py` — normal run filtering, analysis reads, and redaction for imported evidence.
- `services/api/tests/test_runs_surface.py` — three projected runs appear under their three tasks and benchmark.
- `.notes/vision/knowledge/temporal/README.md` — externally captured operator runbook update; never staged in this repository.

---

### Task 1: Add immutable CLI projection provenance

**Files:**
- Create: `services/api/src/ge_api/db/tables/cli_job_imports.py`
- Create: `services/api/migrations/versions/20260828_0500_153_cli_job_imports.py`
- Modify: `services/api/src/ge_api/db/tables/__init__.py`
- Modify: `services/api/src/ge_api/db/schema_revision.py`
- Create: `services/api/tests/test_cli_run_import_models.py`
- Modify: `services/api/tests/test_migrations.py`

**Interfaces:**
- Consumes: existing `JobSubmission`, `CanonicalDatasetPublication`, and exact `(Task.task_id, Task.digest)` identities.
- Produces: `CliJobImport`, `CLI_TASK_RUN`, and `CLI_TRIAL_ANALYSIS` for the import service.

- [ ] **Step 1: Write the failing ORM constraint tests**

Create tests that insert a valid task-run projection, reject a task-run projection without canonical attribution, and accept an analysis projection with no canonical task columns:

```python
async def test_cli_task_run_provenance_requires_exact_attribution(
    session: AsyncSession, users
) -> None:
    row = CliJobImport(
        job_id=uuid4(),
        projection_kind=CLI_TASK_RUN,
        source_harbor_job_id=uuid4(),
        source_trial_id=uuid4(),
        source_job_digest=_digest("job"),
        source_trial_digest=_digest("trial"),
        executed_task_digest=_digest("executed"),
        artifact_ref="jobs/example/2026-08-28__12-00-00/trial-a",
        importer_version="ge.cli-run-import/v1",
    )
    session.add(row)
    with pytest.raises(sa.exc.IntegrityError):
        await session.flush()


async def test_cli_analysis_projection_has_no_task_attribution(
    session: AsyncSession, users, analysis_job: JobSubmission
) -> None:
    row = CliJobImport(
        job_id=analysis_job.job_id,
        projection_kind=CLI_TRIAL_ANALYSIS,
        source_harbor_job_id=uuid4(),
        source_trial_id=uuid4(),
        source_job_digest=_digest("analysis-job"),
        source_trial_digest=_digest("analysis-trial"),
        artifact_ref="jobs/example/analyze/2026-08-28__12-05-00/trial-a",
        importer_version="ge.cli-run-import/v1",
    )
    session.add(row)
    await session.flush()
```

- [ ] **Step 2: Run the model tests and verify they fail**

Run: `uv run pytest services/api/tests/test_cli_run_import_models.py -q`

Expected: collection fails because `CliJobImport` and its constants do not exist.

- [ ] **Step 3: Add the ORM model**

Define one provenance row per projected platform job:

```python
CLI_TASK_RUN = "task_run"
CLI_TRIAL_ANALYSIS = "trial_analysis"


class CliJobImport(Base):
    __tablename__ = "cli_job_imports"
    __table_args__ = (
        sa.UniqueConstraint("source_trial_id", name="uq_cli_import_source_trial"),
        sa.ForeignKeyConstraint(
            ("canonical_task_id", "canonical_task_digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_cli_import_task_exact",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "(projection_kind = 'task_run' "
            "AND executed_task_digest IS NOT NULL "
            "AND canonical_task_id IS NOT NULL "
            "AND canonical_task_digest IS NOT NULL "
            "AND dataset_id IS NOT NULL) OR "
            "(projection_kind = 'trial_analysis' "
            "AND executed_task_digest IS NULL "
            "AND canonical_task_id IS NULL "
            "AND canonical_task_digest IS NULL "
            "AND dataset_id IS NULL)",
            name="projection_shape",
        ),
        digest_check("source_job_digest"),
        digest_check("source_trial_digest"),
        digest_check("executed_task_digest"),
        digest_check("canonical_task_digest"),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    projection_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_harbor_job_id: Mapped[UUID] = mapped_column(
        sa.Uuid, nullable=False, index=True
    )
    source_trial_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    source_job_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_trial_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    executed_task_digest: Mapped[str | None] = mapped_column(sa.Text)
    canonical_task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    canonical_task_digest: Mapped[str | None] = mapped_column(sa.Text)
    dataset_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="RESTRICT"),
    )
    artifact_ref: Mapped[str] = mapped_column(sa.Text, nullable=False)
    importer_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()
```

Keep `artifact_ref` logical and relative. Do not add an absolute-path column.

- [ ] **Step 4: Add and apply the migration**

Create revision `153a1b2c3d4e` with `down_revision = "135b1c2d3e4f"`. Mirror the ORM checks and foreign keys, export `CliJobImport` from `db/tables/__init__.py`, and set:

```python
ALEMBIC_HEAD = "153a1b2c3d4e"
```

- [ ] **Step 5: Add migration drift and round-trip assertions**

Extend `test_migrations.py` to assert the new head upgrades, downgrades to `135b1c2d3e4f`, removes `cli_job_imports`, and upgrades again without drift.

- [ ] **Step 6: Run focused and migration tests**

Run:

```bash
uv run pytest services/api/tests/test_cli_run_import_models.py -q
uv run pytest services/api/tests/test_migrations.py -q
uv run ruff check services/api/src/ge_api/db/tables/cli_job_imports.py services/api/tests/test_cli_run_import_models.py
```

Expected: all pass.

- [ ] **Step 7: Commit the schema unit**

```bash
git add services/api/src/ge_api/db/tables/cli_job_imports.py services/api/src/ge_api/db/tables/__init__.py services/api/src/ge_api/db/schema_revision.py services/api/migrations/versions/20260828_0500_153_cli_job_imports.py services/api/tests/test_cli_run_import_models.py services/api/tests/test_migrations.py
git commit -m "feat: record CLI run projection provenance"
```

---

### Task 2: Inventory accepted run and analysis artifacts without Git

**Files:**
- Create: `services/api/src/ge_api/services/cli_run_artifacts.py`
- Create: `services/api/tests/test_cli_run_artifacts.py`

**Interfaces:**
- Consumes: `load_catalog_snapshot(catalog_root: Path)`, structured `verification.json`, and Harbor's existing `_read_trial_results(job_dir)` reader.
- Produces: `CliRunInventory`, `DatasetRunInventory`, `CliTrialArtifact`, `CliAnalysisArtifact`, `InventoryIssue`, and `inventory_cli_runs`.

- [ ] **Step 1: Write parser tests for exact structured evidence**

Build a fixture with one catalog entry, one `runs[]` record, three source trial results, and three per-trial `analysis.json` documents. Assert:

```python
inventory = inventory_cli_runs(
    catalog_root,
    jobs_root,
    dataset_ids=("example/benchmark",),
    run_ids={},
)

assert len(inventory.datasets) == 1
dataset = inventory.datasets[0]
assert dataset.catalog_dataset_id == "example/benchmark"
assert [trial.task_name for trial in dataset.trials] == [
    "example/task-a",
    "example/task-b",
    "example/task-c",
]
assert [trial.analysis.target_trial_name for trial in dataset.trials] == [
    trial.trial_name for trial in dataset.trials
]
assert inventory.issues == ()
```

Also add tests proving:

- two exact `real_agent` run records require an explicit `run_id` selection;
- `"newest under jobs/example/analyze"` is rejected as non-exact evidence;
- `../outside` and absolute paths are refused;
- an analysis naming another source trial is quarantined;
- a blocked catalog entry is not eligible;
- incomplete or unreadable source trials never become candidates.

- [ ] **Step 2: Run the parser tests and verify they fail**

Run: `uv run pytest services/api/tests/test_cli_run_artifacts.py -q`

Expected: collection fails because `cli_run_artifacts` does not exist.

- [ ] **Step 3: Define the immutable inventory types**

Use frozen dataclasses so later database code cannot silently rewrite evidence:

```python
@dataclass(frozen=True, slots=True)
class CliAnalysisArtifact:
    source_harbor_job_id: UUID
    source_analysis_trial_id: UUID
    target_trial_name: str
    job_ref: str
    trial_ref: str
    job_digest: str
    trial_digest: str
    report_digest: str
    agent: str
    model: str
    job_payload: dict[str, Any]
    trial_candidate: _TrialCandidate


@dataclass(frozen=True, slots=True)
class CliTrialArtifact:
    catalog_dataset_id: str
    verification_run_id: str
    source_harbor_job_id: UUID
    source_trial_id: UUID
    trial_name: str
    task_name: str
    source_task_id_hint: str | None
    executed_task_digest: str
    job_ref: str
    trial_ref: str
    job_digest: str
    trial_digest: str
    job_payload: dict[str, Any]
    trial_candidate: _TrialCandidate
    analysis: CliAnalysisArtifact
```

Keep `Path` objects internal to inventory construction; persisted and reported references are normalized POSIX paths relative to the configured roots.

- [ ] **Step 4: Implement bounded evidence selection**

Implement:

```python
def inventory_cli_runs(
    catalog_root: Path,
    jobs_root: Path,
    *,
    dataset_ids: tuple[str, ...] = (),
    run_ids: Mapping[str, str] | None = None,
) -> CliRunInventory:
    snapshot = load_catalog_snapshot(catalog_root)
    requested = set(dataset_ids)
    selected = tuple(
        entry
        for entry in snapshot.entries
        if not entry.blockers
        and (not requested or entry.definition.catalog_dataset_id in requested)
    )
    datasets: list[DatasetRunInventory] = []
    issues: list[InventoryIssue] = []
    for entry in selected:
        dataset, dataset_issues = _inventory_dataset(
            catalog_root,
            jobs_root,
            entry,
            selected_run_id=(run_ids or {}).get(entry.definition.catalog_dataset_id),
        )
        issues.extend(dataset_issues)
        if dataset is not None:
            datasets.append(dataset)
    return CliRunInventory(tuple(datasets), tuple(issues))
```

The function must:

1. call `load_catalog_snapshot` once;
2. select only entries with no blockers and readiness other than `blocked`;
3. read `<catalog_root>/<dataset.path>/verification.json`;
4. select `runs[]` entries with `kind == "real_agent"`, a non-empty `run_id`, and an exact `jobs/...` value in `job`;
5. require one selected record per dataset unless `run_ids[dataset_id]` names it;
6. strip an optional trailing `/result.json` before resolving the job directory;
7. resolve through a shared `resolve_logical_path(root, value, expected_kind)` that rejects absolute paths, `..`, symlink escape, and the wrong file/directory kind;
8. hash the exact source `result.json`, trial `result.json`, lock, and analysis bytes with `sha256:` prefixes;
9. use `_read_trial_results` so the existing sidecar authority rules remain intact;
10. find each analysis first in the source trial's retained analysis sidecar, then in an exact structured `analyze_job` directory;
11. require the parsed analysis target `trial_name` to equal exactly one source trial.

Do not parse prose to discover paths and do not import a `legacy_block` record.

- [ ] **Step 5: Prove inventory invokes no Git subprocess**

Add:

```python
def forbidden(*args: object, **kwargs: object) -> NoReturn:
    raise AssertionError("inventory must not execute subprocesses")


monkeypatch.setattr(subprocess, "run", forbidden)
inventory_cli_runs(catalog_root, jobs_root)
```

The implementation should not import `subprocess`; this test catches future helper drift.

- [ ] **Step 6: Run focused tests and lint**

Run:

```bash
uv run pytest services/api/tests/test_cli_run_artifacts.py -q
uv run ruff check services/api/src/ge_api/services/cli_run_artifacts.py services/api/tests/test_cli_run_artifacts.py
uv run mypy services/api/src/ge_api/services/cli_run_artifacts.py
```

Expected: all pass.

- [ ] **Step 7: Commit the inventory unit**

```bash
git add services/api/src/ge_api/services/cli_run_artifacts.py services/api/tests/test_cli_run_artifacts.py
git commit -m "feat: inventory accepted CLI run evidence"
```

---

### Task 3: Project one source trial into one normal task run

**Files:**
- Create: `services/api/src/ge_api/services/cli_run_import.py`
- Modify: `services/api/src/ge_api/services/results.py`
- Create: `services/api/tests/test_cli_run_import.py`
- Modify: `services/api/tests/test_corpus_ingest.py`

**Interfaces:**
- Consumes: Task 1's `CliJobImport`; Task 2's inventory records; existing `ingest_job_result`, `TrialAnalysis`, and `record_trial_analysis`.
- Produces: `CliRunImportReport`, `plan_cli_run_import(...)`, and `apply_cli_run_import(...)`.

- [ ] **Step 1: Write failing projection and idempotency tests**

Create a canonical publication with three members and inventory evidence for one three-trial source job. Assert after apply:

```python
report = await apply_cli_run_import(session, inventory.datasets[0], principal)

assert report.created_runs == 3
assert report.created_analyses == 3
assert report.conflicts == 0
assert (
    await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .where(JobSubmission.kind == HARBOR_RUN_KIND)
    )
    == 3
)
assert (
    await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobSubmission)
        .where(JobSubmission.kind == TRIAL_ANALYZE_KIND)
    )
    == 3
)
assert await session.scalar(sa.select(sa.func.count()).select_from(TrialAnalysis)) == 3
```

Query each imported run and assert `JobSubmission.task_id` and `Trial.task_id` equal its canonical task, while `Trial.task_digest` still equals the historical lock digest.

Apply the same inventory again and assert `created_runs == 0`, `created_analyses == 0`, and `already_present == 6`.

- [ ] **Step 2: Write failing conflict and rollback tests**

Cover these exact cases:

- same source trial ID with changed source digest;
- same source trial attributed to another canonical task;
- task name and `source_task_id_hint` resolving to different membership rows;
- missing canonical publication;
- analyzer target mismatch;
- failure on the third trial leaves zero projected jobs, trials, analyses, or provenance rows for that dataset transaction.

- [ ] **Step 3: Run the import tests and verify they fail**

Run: `uv run pytest services/api/tests/test_cli_run_import.py -q`

Expected: collection fails because `cli_run_import` does not exist.

- [ ] **Step 4: Add trusted projection overrides to the shared result writer**

Add `_task_id_override` as a keyword-only parameter to `ingest_trial_result`, then replace its existing task-resolution block with:

```python
task_id = _task_id_override
if task_id is None and task_digest and resolve_task_by_digest:
    task_id = await session.scalar(
        sa.select(Task.task_id).where(Task.digest == task_digest)
    )
```

Add `_record_harbor_job_id` and `_task_id_overrides` as keyword-only parameters to `ingest_job_result`. Change the `Job` upsert value to:

```python
"harbor_job_id": (
    _uuid(result.get("id")) if _record_harbor_job_id else None
),
```

Immediately before calling `ingest_trial_result` for a validated candidate, resolve and pass the override:

```python
task_id_override = (
    _task_id_overrides.get(trial_id)
    if _task_id_overrides is not None and trial_id is not None
    else None
)
rewards, costed = await ingest_trial_result(
    session,
    trial_result,
    job_id=job_id,
    submitted_by=submitted_by,
    litellm_key=litellm_key,
    credential_id=credential_id,
    credential_source=effective_source,
    scrub=scrub,
    resolve_task_by_digest=resolve_task_by_digest,
    _task_id_override=task_id_override,
    _quality_run=quality_run,
    _evidence=candidate.evidence,
)
```

When `_record_harbor_job_id` is false, persist `Job.harbor_job_id = None`; the exact source Harbor ID lives in `CliJobImport`. Pass each candidate's override to `ingest_trial_result`. Add regression tests showing every existing caller retains digest-based resolution and Harbor job IDs by default.

- [ ] **Step 5: Implement canonical publication and task resolution**

Implement:

```python
async def resolve_canonical_target(
    session: AsyncSession,
    artifact: CliTrialArtifact,
) -> CanonicalTarget:
    publication = await session.scalar(
        sa.select(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.name == artifact.catalog_dataset_id)
        .order_by(
            CanonicalDatasetPublication.created_at.desc(),
            CanonicalDatasetPublication.dataset_id.desc(),
        )
        .limit(1)
    )
    if publication is None:
        raise CliRunImportConflict("canonical publication is missing")
    statement = (
        sa.select(CanonicalDatasetTask, Task)
        .join(
            Task,
            sa.and_(
                Task.task_id == CanonicalDatasetTask.task_id,
                Task.digest == CanonicalDatasetTask.task_digest,
            ),
        )
        .where(
            CanonicalDatasetTask.dataset_id == publication.dataset_id,
            CanonicalDatasetTask.harbor_name == artifact.task_name,
        )
    )
    rows = list((await session.execute(statement)).all())
    if len(rows) != 1:
        raise CliRunImportConflict("canonical task attribution is not unique")
    membership, task = rows[0]
    if (
        artifact.source_task_id_hint is not None
        and membership.source_task_id != artifact.source_task_id_hint
    ):
        raise CliRunImportConflict("verification task id disagrees with membership")
    return CanonicalTarget(publication, membership, task)
```

Within that publication, require one `CanonicalDatasetTask` whose `harbor_name` equals the source trial's full `task_name`. When `source_task_id_hint` is present, require the same row's `source_task_id` to equal it. Join the exact `Task` row by `(task_id, task_digest)`. Return no guess when either assertion fails.

- [ ] **Step 6: Implement deterministic task-run projection**

Use stable IDs:

```python
CLI_IMPORT_NAMESPACE = uuid5(NAMESPACE_URL, "general-environments/ge.cli-run-import/v1")


def projected_job_id(kind: str, source_job_id: UUID, source_trial_id: UUID) -> UUID:
    return uuid5(CLI_IMPORT_NAMESPACE, f"{kind}:{source_job_id}:{source_trial_id}")
```

For each source trial:

1. compare an existing `CliJobImport` by source trial ID and all content/attribution fields;
2. create a `JobSubmission(kind=HARBOR_RUN_KIND, task_id=canonical.task_id)` using source timestamps, environment, config, and importing user;
3. create a one-trial projected job payload with one total trial;
4. call `ingest_job_result` with the typed candidate, `_record_harbor_job_id=False`, and `_task_id_overrides={source_trial_id: canonical.task_id}`;
5. set the projected `Job` counters and token/cost totals from the persisted source `Trial` rather than the source job's three-trial aggregate;
6. set run status to failed for a trial exception, cancelled for a cancelled trial, and succeeded for a completed result;
7. insert `CliJobImport` with `projection_kind=CLI_TASK_RUN`, the projected job ID, source Harbor job/trial IDs, both source content digests, executed task digest, canonical task ID/digest, publication dataset ID, logical artifact reference, and importer version.

The `Trial.trial_id` remains Harbor's original source trial ID.

- [ ] **Step 7: Project historical analyzer trials through the merged analysis model**

For each paired analyzer artifact:

1. create a deterministic `JobSubmission(kind=TRIAL_ANALYZE_KIND)` with one analyzer trial;
2. create `TrialAnalysis(job_id=projected_analysis_job_id, source_trial_id=source_trial_id, agent=artifact.agent, model=artifact.model)`;
3. call `ingest_job_result` with `_record_harbor_job_id=False` and `resolve_task_by_digest=False` so the generated analyzer task never attaches to a benchmark task;
4. call `record_trial_analysis(session, projected_analysis_job_id, run_status=RunStatus.SUCCEEDED, run_error=None)` to populate `analysis_trial_id` and the scrubbed report through the existing production parser;
5. insert `CliJobImport` with `projection_kind=CLI_TRIAL_ANALYSIS`, the projected job ID, source analyzer Harbor job/trial IDs, source content digests, logical artifact reference, and importer version; leave every task-attribution column null.

If historical layouts put `analysis.json` only at the analyzer job root, extract the existing report reader in `trial_analysis.py` into:

```python
def read_trial_analysis_report(
    paths: Sequence[Path],
) -> tuple[dict[str, Any] | None, str | None]:
    result_path = next((path for path in paths if path.is_file()), None)
    if result_path is None:
        return None, "analysis result invalid: result artifact is missing"
    try:
        value = json.loads(scrub(result_path.read_text()))
    except json.JSONDecodeError as exc:
        return None, f"analysis result invalid: malformed JSON: {exc.msg}"
    if not isinstance(value, dict):
        return None, "analysis result invalid: result is not an object"
    return value, None
```

Use that function from both `record_trial_analysis` and the historical importer; do not copy or rewrite source artifacts.

- [ ] **Step 8: Implement dry-run planning and atomic apply**

`plan_cli_run_import` may query existing provenance and canonical targets but performs no flush or write. `apply_cli_run_import` accepts one dataset inventory and runs inside one caller-owned transaction. Any conflict raises `CliRunImportConflict`, causing the entire dataset transaction to roll back.

Define the report issue and totals explicitly:

```python
@dataclass(frozen=True, slots=True)
class CliRunImportIssue:
    code: str
    detail: str
    artifact_ref: str | None


@dataclass(frozen=True, slots=True)
class CliRunImportReport:
    catalog_dataset_id: str
    verification_run_id: str
    dry_run: bool
    candidate_runs: int
    candidate_analyses: int
    would_create_runs: int
    would_create_analyses: int
    created_runs: int
    created_analyses: int
    already_present: int
    conflicts: int
    quarantined: tuple[CliRunImportIssue, ...]
    observed_task_run_count: int
```

- [ ] **Step 9: Run service, regression, lint, and type tests**

Run:

```bash
uv run pytest services/api/tests/test_cli_run_import.py services/api/tests/test_corpus_ingest.py -q
uv run ruff check services/api/src/ge_api/services/cli_run_import.py services/api/src/ge_api/services/results.py services/api/tests/test_cli_run_import.py
uv run mypy services/api/src/ge_api/services/cli_run_import.py services/api/src/ge_api/services/results.py
```

Expected: all pass.

- [ ] **Step 10: Commit the projection unit**

```bash
git add services/api/src/ge_api/services/cli_run_import.py services/api/src/ge_api/services/results.py services/api/tests/test_cli_run_import.py services/api/tests/test_corpus_ingest.py
git commit -m "feat: project CLI trials into task runs"
```

---

### Task 4: Add the safe-by-default portfolio command and report

**Files:**
- Modify: `services/api/src/ge_api/cli.py`
- Create: `services/api/tests/test_cli_run_import_cli.py`

**Interfaces:**
- Consumes: `inventory_cli_runs`, `plan_cli_run_import`, and `apply_cli_run_import`.
- Produces: `uv run ge-ingest cli-runs ...` and a stable `ge.cli-run-import-report/v1` JSON document.

- [ ] **Step 1: Write failing CLI default and selection tests**

Assert this command is dry-run by default:

```bash
uv run ge-ingest cli-runs \
  /home/dave/HDD14TB/datasets/harbor-datasets \
  --jobs-root /home/dave/HDD14TB/datasets/jobs \
  --dataset genebench-pro \
  --as-user dev-admin \
  --report /tmp/genebench-cli-runs.json
```

The tests must prove no write service is called without `--apply`, repeated `--dataset` values narrow the inventory, and `--run-id DATASET=RUN_ID` resolves an otherwise ambiguous verification file.

- [ ] **Step 2: Write failing report and exit-code tests**

Pin these outcomes:

- `0`: every selected dataset is clean or already imported;
- `1`: at least one dataset is quarantined or conflicts;
- `2`: invalid arguments, catalog, paths, or report destination;
- JSON is written atomically by replacing a sibling temporary file;
- the report contains candidate, created, existing, quarantined, and observed database counts per dataset;
- dry-run reports `created_runs == 0` while `would_create_runs == 3`.

- [ ] **Step 3: Run the CLI tests and verify they fail**

Run: `uv run pytest services/api/tests/test_cli_run_import_cli.py -q`

Expected: parser rejects `cli-runs` because the command does not exist.

- [ ] **Step 4: Add a dedicated parser instead of reusing the mutation-first common parser**

Add:

```python
cli_runs = sub.add_parser(
    "cli-runs",
    help="Project accepted historical CLI trials into task-specific runs.",
)
cli_runs.add_argument("catalog_root", type=Path)
cli_runs.add_argument("--jobs-root", type=Path, required=True)
cli_runs.add_argument("--dataset", action="append", default=[])
cli_runs.add_argument("--run-id", action="append", default=[], metavar="DATASET=RUN_ID")
cli_runs.add_argument("--as-user", default=DEFAULT_OWNER)
cli_runs.add_argument("--report", type=Path, required=True)
cli_runs.add_argument(
    "--apply",
    action="store_true",
    help="Write the reviewed inventory. Without this flag the command is read-only.",
)
```

Do not add Git revision or checkout arguments.

- [ ] **Step 5: Implement per-dataset transaction boundaries**

Inventory all selected datasets first. In dry-run mode, open one read session and call only `plan_cli_run_import`. In apply mode, open a fresh `session_scope()` for each dataset so a failure rolls back that dataset without undoing earlier clean datasets. Continue producing the complete report, then return exit `1` when any selected dataset failed.

- [ ] **Step 6: Implement atomic JSON report output**

Serialize with sorted keys and a trailing newline:

```python
payload = {
    "schema_version": "ge.cli-run-import-report/v1",
    "dry_run": not args.apply,
    "catalog_root": str(args.catalog_root.resolve()),
    "jobs_root": str(args.jobs_root.resolve()),
    "datasets": [asdict(report) for report in reports],
    "totals": totals(reports),
}
```

The persisted database and public API never receive the two absolute root fields; they are operator-local report context only.

- [ ] **Step 7: Prove the command executes zero Git operations**

Patch `subprocess.run`, `subprocess.check_call`, and `subprocess.check_output` to raise in the CLI tests, then execute both dry-run and apply against fixtures. Neither path may call them.

- [ ] **Step 8: Run tests and static checks**

Run:

```bash
uv run pytest services/api/tests/test_cli_run_import_cli.py -q
uv run ruff check services/api/src/ge_api/cli.py services/api/tests/test_cli_run_import_cli.py
uv run mypy services/api/src/ge_api/cli.py
```

Expected: all pass.

- [ ] **Step 9: Commit the operator command**

```bash
git add services/api/src/ge_api/cli.py services/api/tests/test_cli_run_import_cli.py
git commit -m "feat: add historical CLI run import command"
```

---

### Task 5: Prove normal run, benchmark, analysis, and visibility behavior

**Files:**
- Modify: `services/api/tests/test_runs_surface.py`
- Create: `services/api/tests/test_cli_run_import_api.py`
- Modify: `services/api/tests/test_trial_visibility_api.py`
- Modify: `.notes/vision/knowledge/temporal/README.md` (external knowledge store; do not stage)

**Interfaces:**
- Consumes: completed importer and the already-merged `GET /trials/{id}/analysis` API/UI contract.
- Produces: end-to-end behavior proof and the operator runbook.

- [ ] **Step 1: Add a three-task run-surface integration test**

After importing one three-trial fixture, call `list_runs` and assert:

```python
rows, total = await list_runs(
    session,
    principal,
    dataset_id=publication.dataset_id,
    limit=50,
    offset=0,
)
assert total == 3
assert {row.job.task_id for row in rows} == {
    task_a.task_id,
    task_b.task_id,
    task_c.task_id,
}
assert all(len(row.trial_ids) == 1 for row in rows)
```

For each task-specific filter, assert exactly one run. Also assert the three `trial_analyze` jobs do not appear with no filters.

- [ ] **Step 2: Add historical-analysis API tests**

For each imported source trial, call `GET /trials/{trial_id}/analysis` and assert status `succeeded`, the source trial ID, analyzer agent/model, and the exact scrubbed reward-hacking/task-specification report.

As another user viewing a public benchmark task, assert the endpoint contains no absolute `catalog_root`, `jobs_root`, `artifact_ref`, `trial_uri`, or runner configuration. As the owner, assert the normal source trial detail and artifact routes still work from the retained CLI output directory.

- [ ] **Step 3: Run all focused API and importer tests**

Run:

```bash
uv run pytest \
  services/api/tests/test_cli_run_import_models.py \
  services/api/tests/test_cli_run_artifacts.py \
  services/api/tests/test_cli_run_import.py \
  services/api/tests/test_cli_run_import_cli.py \
  services/api/tests/test_cli_run_import_api.py \
  services/api/tests/test_runs_surface.py \
  services/api/tests/test_trial_visibility_api.py -q
```

Expected: all pass.

- [ ] **Step 4: Run the API quality gate**

Run:

```bash
uv run ruff check services/api/src services/api/tests
uv run mypy services/api/src/ge_api
uv run pytest services/api/tests -q
```

Expected: all pass. If unrelated billing-gated or external-service tests are excluded by the repository's standard markers, record the exact deselection in the final verification report.

- [ ] **Step 5: Document the operational workflow in the external knowledge store**

Add a “Historical CLI runs” section to `.notes/vision/knowledge/temporal/README.md` containing:

1. the three-runs/three-analyses cardinality;
2. the dry-run command;
3. how to read `would_create`, `already_present`, `quarantined`, and conflict totals;
4. the one-dataset `--apply` command;
5. database/API verification commands;
6. the bulk follow-up command;
7. the guarantee that the command runs no Git operations;
8. recovery: fix evidence selection and rerun because import is idempotent.

Do not stage `.notes`; its symlink target is captured outside this repository.

- [ ] **Step 6: Commit the integration proof**

```bash
git add services/api/tests/test_cli_run_import_api.py services/api/tests/test_runs_surface.py services/api/tests/test_trial_visibility_api.py
git commit -m "test: prove imported CLI runs behave normally"
```

---

### Task 6: Dry-run and apply the real historical evidence incrementally

**Files:**
- Create during operation: an operator-selected report path outside the repository, such as `/home/dave/HDD14TB/datasets/reports/cli-run-import-2026-08-28.json`
- Modify after observation: `.notes/vision/knowledge/temporal/README.md` (external knowledge store; do not stage)

**Interfaces:**
- Consumes: the finished command and the real catalog/jobs roots.
- Produces: imported production rows plus an auditable net-results report.

- [ ] **Step 1: Inventory all eligible finished datasets without writes**

Run:

```bash
mkdir -p /home/dave/HDD14TB/datasets/reports
uv run ge-ingest cli-runs \
  /home/dave/HDD14TB/datasets/harbor-datasets \
  --jobs-root /home/dave/HDD14TB/datasets/jobs \
  --as-user dev-admin \
  --report /home/dave/HDD14TB/datasets/reports/cli-run-import-2026-08-28.json
```

Expected: JSON report created, zero database rows created, and exact quarantines for ambiguous or prose-only evidence.

- [ ] **Step 2: Analyze the net report before applying**

Run:

```bash
jq '{dry_run, totals, quarantined: [.datasets[] | select((.quarantined | length) > 0) | {catalog_dataset_id, quarantined}]}' \
  /home/dave/HDD14TB/datasets/reports/cli-run-import-2026-08-28.json
```

Expected: every apply candidate shows three task runs, three paired analyses, one canonical task per trial, and no conflict.

- [ ] **Step 3: Apply one representative dataset**

Use `genebench-pro`, whose accepted job and three analyzer outputs were already inspected:

```bash
uv run ge-ingest cli-runs \
  /home/dave/HDD14TB/datasets/harbor-datasets \
  --jobs-root /home/dave/HDD14TB/datasets/jobs \
  --dataset genebench-pro \
  --as-user dev-admin \
  --apply \
  --report /home/dave/HDD14TB/datasets/reports/genebench-pro-cli-run-apply.json
```

Expected: three created runs, three created analyses, zero conflict, zero quarantine.

- [ ] **Step 4: Verify the representative dataset through application reads**

Query the benchmark/task/run APIs or use their service functions and prove:

- benchmark run count increased by three;
- each of the three canonical tasks has exactly its one imported run;
- every run links to one original source trial;
- each source trial's analysis endpoint returns its paired report;
- no analyzer job appears on `/runs`.

- [ ] **Step 5: Prove production replay is a no-op**

Re-run the exact `genebench-pro --apply` command with a new report filename. Expected: zero created runs, zero created analyses, six already-present projections.

- [ ] **Step 6: Apply the remaining clean inventory**

Re-run the portfolio command with `--apply` and a new report path. Ambiguous datasets remain quarantined; clean datasets commit independently.

- [ ] **Step 7: Record observed counts in the external runbook**

Append the report path, application date, created/already-present totals, and remaining quarantine reasons to `.notes/vision/knowledge/temporal/README.md`. Keep local absolute paths in the operator-only knowledge store, not public API payloads.

- [ ] **Step 8: Confirm the operational rollout changed no tracked repository files**

Run `git status --short`, confirm `.notes` remains excluded from staging, and do not create a commit for database-only operational changes.

---

## Final Verification Checklist

- [ ] `uv run pytest services/api/tests -q` passes under the standard repository markers.
- [ ] `uv run ruff check services/api/src services/api/tests` passes.
- [ ] `uv run mypy services/api/src/ge_api` passes.
- [ ] Alembic head is `155a1b2c3d4e` and `alembic check` reports no drift.
- [ ] One source job with three task trials appears as exactly three ordinary runs.
- [ ] Each run and trial carries its canonical task ID while retaining the historical executed digest.
- [ ] Three analyzer outputs appear through the existing analysis endpoint/UI and create zero runs.
- [ ] Dry run writes no database rows.
- [ ] Re-apply writes no duplicate rows.
- [ ] Conflict and ambiguity roll back the affected dataset.
- [ ] No Git subprocess executes during inventory or apply.
- [ ] Public reads expose no machine-local artifact paths.
- [ ] `.notes` remains outside staged repository changes.
