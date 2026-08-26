# Dataset Import Admin UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Complete ticket 117 with an admin-only Settings surface that syncs the beast catalog, starts and observes one-dataset publication runs, and durably cancels active runs.

**Architecture:** Extend the existing FastAPI/Temporal control plane with an idempotent cancellation intent and a workflow-side cancellation finalizer. Add a focused Zod HTTP client and TanStack Query hook boundary in the web app, then render the durable server projection under `/settings?section=dataset-imports`; the browser never invents pipeline state and never fetches pipeline data for a non-admin.

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy 2 async, Temporal Python SDK, pytest, Next.js 16 App Router, React 19, TypeScript 5.9, TanStack Query 5, Zod 4, Vitest, Testing Library, Tailwind CSS.

**Spec:** `docs/superpowers/specs/2026-08-26-dataset-import-admin-ui-design.md`

## Global Constraints

- Keep `/settings` as the only top-level destination; select dataset imports with `/settings?section=dataset-imports`.
- Render the `Dataset imports` selector and surface only when `capabilities.isAdmin` is true.
- A non-admin crafted URL must issue zero requests to `/dataset-pipelines`.
- Catalog sync is explicit; opening the page must never call `POST /dataset-pipelines/sync`.
- The server remains authoritative for readiness, conflicts, terminal state, and run progress.
- Poll runs every 2,000 ms only while one visible run has status `dispatching`, `queued`, `running`, or `cancel_requested`.
- Persist `cancel_requested` before dispatching Temporal cancellation; repeated cancellation requests are safe.
- Cancellation finalization retains staging evidence; ticket 124 is the sole owner of envelope reclamation and no recursive deletion is introduced here.
- Never roll back a committed publication; retain `publication_dataset_id` on a cancelled run.
- Keep PR #89's benchmark hierarchy work outside this change and link successful publications to `/benchmarks/{publication_dataset_id}`.

## File Map

- Modify `services/api/src/ge_api/services/dataset_pipelines.py`: cancellation domain rules and durable intent persistence.
- Modify `services/api/src/ge_api/routers/dataset_pipelines.py`: admin-only cancellation route and stable HTTP errors.
- Modify `services/api/tests/test_dataset_pipelines_api.py`: service and HTTP cancellation contract tests.
- Modify `services/orchestrator/src/ge_orchestrator/dataset_workflow.py`: catch Temporal cancellation, finalize the projection, and re-raise cancellation.
- Modify `services/orchestrator/src/ge_orchestrator/dataset_activities.py`: register the non-destructive cancellation finalizer.
- Modify `services/orchestrator/tests/test_dataset_workflow.py`: cancelled Temporal outcome and finalizer ordering.
- Modify `services/orchestrator/tests/test_dataset_activities.py`: cancelled database projection and evidence retention.
- Create `web/src/data/dataset-pipeline-client.ts`: Zod wire contract, camel-case domain types, and five HTTP operations.
- Create `web/src/data/dataset-pipeline-client.test.ts`: schema, request, identity-header, and structured-error tests.
- Create `web/src/data/dataset-pipeline-hooks.ts`: query keys, enabled gates, 2-second polling, mutations, and invalidation.
- Create `web/src/data/dataset-pipeline-hooks.test.tsx`: enabled-gate, polling, and invalidation tests.
- Modify `web/src/app/(app)/settings/page.tsx`: parse the durable section query parameter on the server.
- Modify `web/src/app/(app)/settings/settings-surface.tsx`: render the section selector and enforce the admin guard before mounting import hooks.
- Create `web/src/app/(app)/settings/credentials-settings-section.tsx`: preserve the existing vault surface behind a focused child component.
- Create `web/src/app/(app)/settings/dataset-imports.tsx`: catalog controls, definition table, recent-run table, import and cancel actions.
- Create `web/src/app/(app)/settings/settings-surface.test.tsx`: selector, URL, authorization, and explicit-sync tests.
- Create `web/src/app/(app)/settings/dataset-imports.test.tsx`: definitions, metrics, errors, links, and mutation-state tests.
- Regenerate `services/api/openapi.json`: include the cancellation route contract.

---

### Task 1: Durable Cancellation Intent and HTTP Contract

**Files:**
- Modify: `services/api/src/ge_api/services/dataset_pipelines.py`
- Modify: `services/api/src/ge_api/routers/dataset_pipelines.py`
- Test: `services/api/tests/test_dataset_pipelines_api.py`

**Interfaces:**
- Consumes: `DatasetWorkflowClient.cancel(*, workflow_id: str) -> None` and `DatasetPipelineRun.status`.
- Produces: `request_cancel(session: AsyncSession, workflow: DatasetWorkflowClient, *, run_id: UUID) -> DatasetPipelineRun`.
- Produces: `PipelineRunNotFound`, `PipelineRunTerminal(status: str)`, and `PipelineCancellationDispatchFailed`.
- Produces: `POST /dataset-pipelines/runs/{run_id}/cancel -> 202 DatasetPipelineRunRead` for admins.

- [ ] **Step 1: Add failing service tests for intent ordering, idempotency, and dispatch failure**

Add a workflow double whose `cancel` method reloads the row and records the persisted state, then cover a first request, a repeated `cancel_requested` request, and a dispatch exception:

```python
@dataclass
class CancellingWorkflowClient:
    session: AsyncSession
    cancelled: list[str] = field(default_factory=list)
    fail_cancel: bool = False

    async def cancel(self, *, workflow_id: str) -> None:
        run = await self.session.scalar(
            sa.select(DatasetPipelineRun).where(
                DatasetPipelineRun.workflow_id == workflow_id
            )
        )
        assert run is not None
        assert run.status == "cancel_requested"
        self.cancelled.append(workflow_id)
        if self.fail_cancel:
            raise RuntimeError("temporal unavailable")


async def test_cancel_persists_intent_before_temporal_and_reissues_safely(
    session, users
) -> None:
    run = await _started_run(session, users["admin"])
    workflow = CancellingWorkflowClient(session=session)

    first = await request_cancel(session, workflow, run_id=run.run_id)
    second = await request_cancel(session, workflow, run_id=run.run_id)

    assert first.status == second.status == "cancel_requested"
    assert workflow.cancelled == [run.workflow_id, run.workflow_id]


async def test_cancel_dispatch_failure_retains_retryable_intent(session, users) -> None:
    run = await _started_run(session, users["admin"])
    workflow = CancellingWorkflowClient(session=session, fail_cancel=True)

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, workflow, run_id=run.run_id)

    await session.refresh(run)
    assert run.status == "cancel_requested"
    assert run.error_code == "cancellation_dispatch_failed"
    assert run.error_detail == "Temporal cancellation could not be dispatched"
```

Add this fixture helper beside the workflow doubles, and import `AsyncSession`, the three new exceptions, and `request_cancel`:

```python
async def _started_run(session: AsyncSession, requested_by: str) -> DatasetPipelineRun:
    entry = _entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    return await start_run(
        session,
        RecordingWorkflowClient(),
        definition_id=definition.definition_id,
        requested_by=requested_by,
    )
```

- [ ] **Step 2: Run the focused service tests and verify the red state**

Run:

```bash
uv run pytest services/api/tests/test_dataset_pipelines_api.py -q -k 'cancel_persists or cancel_dispatch_failure'
```

Expected: collection fails because `request_cancel` and the cancellation exceptions do not exist.

- [ ] **Step 3: Implement the cancellation service**

Add these exception types and service function. Keep raw Temporal exception text out of `error_detail`:

```python
_TERMINAL_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


class PipelineRunNotFound(LookupError):
    pass


class PipelineRunTerminal(RuntimeError):
    def __init__(self, status: str) -> None:
        self.status = status
        super().__init__(f"dataset pipeline run is already {status}")


class PipelineCancellationDispatchFailed(RuntimeError):
    pass


async def request_cancel(
    session: AsyncSession,
    workflow: DatasetWorkflowClient,
    *,
    run_id: UUID,
) -> DatasetPipelineRun:
    run = await session.get(DatasetPipelineRun, run_id)
    if run is None:
        raise PipelineRunNotFound(run_id)
    if run.status in _TERMINAL_RUN_STATUSES:
        raise PipelineRunTerminal(run.status)

    run.status = "cancel_requested"
    run.error_code = None
    run.error_detail = None
    await session.commit()

    workflow_id = run.workflow_id or f"dataset-publish-{run.run_id}"
    try:
        await workflow.cancel(workflow_id=workflow_id)
    except Exception as exc:
        await session.refresh(run)
        if run.status in _TERMINAL_RUN_STATUSES:
            return run
        run.status = "cancel_requested"
        run.error_code = "cancellation_dispatch_failed"
        run.error_detail = "Temporal cancellation could not be dispatched"
        await session.commit()
        raise PipelineCancellationDispatchFailed from exc
    return run
```

Export all four new names from `__all__`.

- [ ] **Step 4: Add failing route tests for authorization, missing runs, terminal runs, and retryable dispatch errors**

Append HTTP tests using the existing `client`, `api_app`, `session`, and `users` fixtures:

```python
async def test_only_admin_can_cancel_an_active_pipeline(
    client, api_app, session, users
) -> None:
    run = await _started_run(session, users["admin"])
    workflow = CancellingWorkflowClient(session=session)
    api_app.state.dataset_workflow_client = workflow

    forbidden = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["contributor"]},
    )
    accepted = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )

    assert forbidden.status_code == 403
    assert accepted.status_code == 202
    assert accepted.json()["status"] == "cancel_requested"


async def test_cancel_reports_missing_terminal_and_dispatch_failures(
    client, api_app, session, users
) -> None:
    missing = await client.post(
        f"/dataset-pipelines/runs/{uuid4()}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "pipeline_run_not_found"

    run = await _started_run(session, users["admin"])
    run.status = "succeeded"
    run.stage = "complete"
    await session.commit()
    terminal = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )
    assert terminal.status_code == 409
    assert terminal.json()["detail"] == {
        "code": "pipeline_run_terminal",
        "status": "succeeded",
    }
```

Add this dispatch-failure route test:

```python
async def test_cancel_dispatch_failure_is_stable_and_retryable(
    client, api_app, session, users
) -> None:
    run = await _started_run(session, users["admin"])
    api_app.state.dataset_workflow_client = CancellingWorkflowClient(
        session=session,
        fail_cancel=True,
    )

    response = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == {"code": "cancellation_dispatch_failed"}
    await session.refresh(run)
    assert run.status == "cancel_requested"
    assert run.error_code == "cancellation_dispatch_failed"
```

- [ ] **Step 5: Implement the admin cancellation route**

Register the route before `/{definition_id}/runs` so the static `/runs/...` path is unambiguous:

```python
@router.post(
    "/runs/{run_id}/cancel",
    response_model=DatasetPipelineRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def cancel_dataset_pipeline_run(
    principal: Admin,
    session: DbSession,
    workflow: WorkflowClient,
    run_id: UUID,
) -> DatasetPipelineRunRead:
    del principal
    try:
        run = await request_cancel(session, workflow, run_id=run_id)
    except PipelineRunNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "pipeline_run_not_found"},
        ) from exc
    except PipelineRunTerminal as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "pipeline_run_terminal", "status": exc.status},
        ) from exc
    except PipelineCancellationDispatchFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "cancellation_dispatch_failed"},
        ) from exc
    return DatasetPipelineRunRead.model_validate(run)
```

- [ ] **Step 6: Run the API tests and commit**

Run:

```bash
uv run pytest services/api/tests/test_dataset_pipelines_api.py -q
uv run ruff check services/api/src/ge_api/services/dataset_pipelines.py services/api/src/ge_api/routers/dataset_pipelines.py services/api/tests/test_dataset_pipelines_api.py
uv run mypy services/api/src/ge_api/services/dataset_pipelines.py services/api/src/ge_api/routers/dataset_pipelines.py
```

Expected: all commands pass.

Commit:

```bash
git add services/api/src/ge_api/services/dataset_pipelines.py services/api/src/ge_api/routers/dataset_pipelines.py services/api/tests/test_dataset_pipelines_api.py
git commit -m "feat(117): add durable dataset run cancellation"
```

---

### Task 2: Temporal Cancellation Finalization

**Files:**
- Modify: `services/orchestrator/src/ge_orchestrator/dataset_workflow.py`
- Modify: `services/orchestrator/src/ge_orchestrator/dataset_activities.py`
- Test: `services/orchestrator/tests/test_dataset_workflow.py`
- Test: `services/orchestrator/tests/test_dataset_activities.py`

**Interfaces:**
- Consumes: `DatasetWorkflowInput(run_id: str, definition_id: str)`.
- Produces: `DatasetCancellationInput(run_id: str)` and registered activity name `dataset_mark_cancelled`.
- Preserves: the workflow result is cancelled after finalization; it never returns a successful result from the cancellation branch.

- [ ] **Step 1: Write the failing activity test for a non-destructive cancelled projection**

```python
async def test_mark_cancelled_completes_projection_without_deleting_evidence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = tmp_path / "run-envelope"
    evidence.mkdir()
    (evidence / "harbor-dataset-manifest.v1.json").write_text("{}")
    activities = DatasetActivities()
    updates: list[tuple[str, dict[str, object]]] = []

    async def record_update(run_id: str, **values: object) -> None:
        updates.append((run_id, values))

    monkeypatch.setattr(activities, "_update", record_update)
    await activities.mark_cancelled(DatasetCancellationInput(run_id="run-1"))

    assert evidence.is_dir()
    assert updates[0][0] == "run-1"
    assert updates[0][1]["status"] == "cancelled"
    assert updates[0][1]["stage"] == "complete"
    assert isinstance(updates[0][1]["finished_at"], datetime)
```

Import `datetime` and `DatasetCancellationInput` in the test.

- [ ] **Step 2: Run the activity test and verify the red state**

Run:

```bash
uv run pytest services/orchestrator/tests/test_dataset_activities.py::test_mark_cancelled_completes_projection_without_deleting_evidence -q
```

Expected: collection fails because `DatasetCancellationInput` and `mark_cancelled` do not exist.

- [ ] **Step 3: Implement and register the cancellation finalizer**

In `dataset_workflow.py` add and export:

```python
@dataclass(frozen=True)
class DatasetCancellationInput:
    run_id: str
```

In `dataset_activities.py`, import it and add:

```python
@activity.defn(name="dataset_mark_cancelled")
async def mark_cancelled(self, request: DatasetCancellationInput) -> None:
    # Ticket 124 owns envelope reclamation. Cancellation retains the same
    # inspectable evidence as success and never recursively deletes a path.
    await self._update(
        request.run_id,
        stage="complete",
        status="cancelled",
        finished_at=datetime.now(UTC),
    )
```

Append `self.mark_cancelled` to `DatasetActivities.all()`.

- [ ] **Step 4: Write the failing workflow cancellation test**

Extend `SuccessfulActivities` with a `dataset_mark_cancelled` activity and register it. Then add a blocking activity double and cancel the workflow handle:

```python
class BlockingActivities(SuccessfulActivities):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    @activity.defn(name="dataset_prepare")
    async def prepare(self, request: DatasetWorkflowInput) -> int:
        self.calls.append("prepare")
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_workflow_finalizes_projection_and_preserves_cancelled_outcome() -> None:
    activities = BlockingActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-cancel-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                DatasetWorkflowInput(run_id=str(uuid4()), definition_id=str(uuid4())),
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            await asyncio.wait_for(activities.started.wait(), timeout=5)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()

    assert isinstance(caught.value.cause, CancelledError)
    assert activities.calls == ["prepare", "mark_cancelled"]
```

Use `temporalio.exceptions.CancelledError` for the result cause assertion. Give `SuccessfulActivities` this exact activity:

```python
@activity.defn(name="dataset_mark_cancelled")
async def mark_cancelled(self, request: DatasetCancellationInput) -> None:
    self.calls.append("mark_cancelled")
```

- [ ] **Step 5: Run the workflow test and verify the red state**

Run:

```bash
uv run pytest services/orchestrator/tests/test_dataset_workflow.py::test_workflow_finalizes_projection_and_preserves_cancelled_outcome -q
```

Expected: the run is cancelled without invoking `dataset_mark_cancelled`.

- [ ] **Step 6: Catch cancellation, finalize, and re-raise**

Import `asyncio`, define a 30-second finalizer timeout, and add a focused helper so cancellation finalization cannot inherit the 24-hour data-processing timeout:

```python
_FINALIZER_TIMEOUT = timedelta(seconds=30)


async def _finalizer_activity(name: str, request: object) -> None:
    await workflow.execute_activity(
        name,
        request,
        start_to_close_timeout=_FINALIZER_TIMEOUT,
        retry_policy=_RETRY_POLICY,
        result_type=type(None),
    )
```

Add this branch before `except ActivityError`:

```python
except asyncio.CancelledError:
    await _finalizer_activity(
        "dataset_mark_cancelled",
        DatasetCancellationInput(run_id=request.run_id),
    )
    raise
```

This follows Temporal Python's supported cancellation pattern: the workflow may schedule a cleanup activity after catching `asyncio.CancelledError`, then re-raise to preserve the cancelled outcome.

- [ ] **Step 7: Prevent `prepare` from erasing a persisted cancellation intent**

Add this failing activity unit test, which proves `prepare` requests cancellation-preserving status projection:

```python
async def test_prepare_does_not_overwrite_a_persisted_cancel_intent(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "dataset.toml"
    manifest.write_text("tasks = []\n[dataset]\nname='x'\nversion='1'\n")
    context = SimpleNamespace(
        source_root=tmp_path,
        source_tasks_path=PurePosixPath("."),
        definition=SimpleNamespace(task_count=0),
    )
    activities = DatasetActivities()
    updates: list[tuple[bool, dict[str, object]]] = []

    async def load_context(request: DatasetWorkflowInput):
        return context

    async def record_update(
        run_id: str,
        *,
        preserve_cancel_requested: bool = False,
        **values: object,
    ) -> None:
        updates.append((preserve_cancel_requested, values))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_assert_revisions", lambda value: None)
    monkeypatch.setattr(activities, "_update", record_update)

    assert (
        await activities.prepare(
            DatasetWorkflowInput(run_id="run", definition_id="definition")
        )
        == 0
    )
    assert updates[0][0] is True
    assert updates[0][1]["status"] == "running"
```

Then extend `_update` with that keyword-only flag. When it is true, assign `status` with a SQL `case` expression that leaves `cancel_requested` unchanged:

```python
async def _update(
    self,
    run_id: str,
    *,
    preserve_cancel_requested: bool = False,
    **values: object,
) -> None:
    if preserve_cancel_requested and "status" in values:
        desired = values["status"]
        values["status"] = sa.case(
            (
                DatasetPipelineRun.status == "cancel_requested",
                DatasetPipelineRun.status,
            ),
            else_=desired,
        )
    async with session_scope(self._settings) as session:
        result = await session.execute(
            sa.update(DatasetPipelineRun)
            .where(DatasetPipelineRun.run_id == UUID(run_id))
            .values(**values)
        )
        if getattr(result, "rowcount", None) != 1:
            raise ApplicationError(
                "pipeline_run_missing",
                type="pipeline_run_missing",
                non_retryable=True,
            )
```

Call `prepare` with `preserve_cancel_requested=True`. Do not use the flag for terminal `cleanup`, `mark_failed`, or `mark_cancelled`; a terminal transition that wins the race remains authoritative.

- [ ] **Step 8: Run the orchestrator tests and commit**

Run:

```bash
uv run pytest services/orchestrator/tests/test_dataset_workflow.py services/orchestrator/tests/test_dataset_activities.py -q
uv run ruff check services/orchestrator/src/ge_orchestrator/dataset_workflow.py services/orchestrator/src/ge_orchestrator/dataset_activities.py services/orchestrator/tests/test_dataset_workflow.py services/orchestrator/tests/test_dataset_activities.py
uv run mypy services/orchestrator/src/ge_orchestrator/dataset_workflow.py services/orchestrator/src/ge_orchestrator/dataset_activities.py
```

Expected: all commands pass.

Commit:

```bash
git add services/orchestrator/src/ge_orchestrator/dataset_workflow.py services/orchestrator/src/ge_orchestrator/dataset_activities.py services/orchestrator/tests/test_dataset_workflow.py services/orchestrator/tests/test_dataset_activities.py
git commit -m "feat(117): finalize cancelled dataset workflows"
```

---

### Task 3: Typed Web Pipeline Client

**Files:**
- Create: `web/src/data/dataset-pipeline-client.ts`
- Create: `web/src/data/dataset-pipeline-client.test.ts`

**Interfaces:**
- Consumes: the five `/dataset-pipelines` HTTP endpoints and `X-Dev-User` identity header convention.
- Produces: `DatasetPipelineDefinition`, `DatasetPipelineRun`, `DatasetCatalogSync`, `DatasetPipelinePage<T>`, `PipelinePageRequest`, and `DatasetPipelineRequestError`.
- Produces: `fetchDatasetPipelineDefinitions`, `fetchDatasetPipelineRuns`, `syncDatasetPipelineCatalog`, `startDatasetPipelineRun`, and `cancelDatasetPipelineRun`.

- [ ] **Step 1: Write failing schema and request tests**

Test a complete definition page and run page, including `0` metrics and nullable fields. Then verify each mutation's URL, method, header, response mapping, and structured error:

```typescript
it("maps run zeroes without treating them as missing", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(okJson({
    items: [runWire({ task_total: 0, failure_total: 0, logical_bytes: 0 })],
    total: 1,
    limit: 50,
    offset: 0,
  })));

  const page = await fetchDatasetPipelineRuns("dev-admin", { limit: 50, offset: 0 });

  expect(page.items[0]).toMatchObject({
    taskTotal: 0,
    failureTotal: 0,
    logicalBytes: 0,
  });
  expect(fetch).toHaveBeenCalledWith(
    "http://localhost:8000/dataset-pipelines/runs?limit=50&offset=0",
    expect.objectContaining({
      method: "GET",
      headers: { "X-Dev-User": "dev-admin" },
    }),
  );
});

it("posts cancellation and preserves structured failure codes", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(okJson(runWire({
    status: "cancel_requested",
  }))));
  await cancelDatasetPipelineRun(RUN_ID, "dev-admin");
  expect(fetch).toHaveBeenCalledWith(
    `http://localhost:8000/dataset-pipelines/runs/${RUN_ID}/cancel`,
    expect.objectContaining({ method: "POST" }),
  );

  vi.mocked(fetch).mockResolvedValueOnce(errorJson(409, {
    detail: { code: "pipeline_run_terminal", status: "succeeded" },
  }));
  await expect(cancelDatasetPipelineRun(RUN_ID, "dev-admin")).rejects.toMatchObject({
    status: 409,
    code: "pipeline_run_terminal",
  });
});
```

Define local `okJson`, `errorJson`, `definitionWire`, and `runWire` factories with every required wire field so malformed omissions are observable.

- [ ] **Step 2: Run client tests and verify the red state**

Run:

```bash
cd web && pnpm exec vitest run src/data/dataset-pipeline-client.test.ts
```

Expected: the new client module cannot be resolved.

- [ ] **Step 3: Implement Zod schemas, domain mapping, and HTTP operations**

Use closed status/stage schemas and a generic page mapper:

```typescript
const runStatusSchema = z.enum([
  "dispatching", "queued", "running", "succeeded", "failed",
  "cancel_requested", "cancelled",
]);
const runStageSchema = z.enum([
  "queued", "prepare", "convert", "curate", "publish",
  "verify", "replay", "cleanup", "complete",
]);
const pageEnvelope = <T extends z.ZodType>(item: T) => z.object({
  items: z.array(item),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});
```

Expose these camel-case immutable interfaces:

```typescript
export interface PipelinePageRequest {
  readonly limit: number;
  readonly offset: number;
}

export interface DatasetPipelinePage<T> extends PipelinePageRequest {
  readonly items: readonly T[];
  readonly total: number;
}

export interface DatasetPipelineDefinition {
  readonly definitionId: string;
  readonly catalogDatasetId: string;
  readonly manifestPath: string;
  readonly sourceId: string;
  readonly sourceRevision: string;
  readonly family: string;
  readonly readiness: string;
  readonly taskCount: number;
  readonly adapterName: string;
  readonly adapterVersion: string;
  readonly mappingDigest: string;
  readonly catalogCommit: string;
  readonly catalogDigest: string;
  readonly pluginCommit: string;
  readonly blockedReasons: readonly string[];
  readonly active: boolean;
  readonly observedAt: string;
}

export type DatasetPipelineRunStatus = z.infer<typeof runStatusSchema>;
export type DatasetPipelineRunStage = z.infer<typeof runStageSchema>;

export interface DatasetPipelineRun {
  readonly runId: string;
  readonly definitionId: string;
  readonly workflowId: string | null;
  readonly status: DatasetPipelineRunStatus;
  readonly stage: DatasetPipelineRunStage;
  readonly requestedBy: string;
  readonly conversionIdentity: string;
  readonly manifestDigest: string | null;
  readonly publicationDatasetId: string | null;
  readonly taskTotal: number | null;
  readonly failureTotal: number | null;
  readonly logicalBytes: number | null;
  readonly uniqueBytes: number | null;
  readonly dedupRatio: number | null;
  readonly walkSeconds: number | null;
  readonly uploadSeconds: number | null;
  readonly replayVerified: boolean | null;
  readonly errorCode: string | null;
  readonly createdAt: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
}

export interface DatasetCatalogSync {
  readonly active: number;
  readonly blocked: number;
  readonly catalogCommit: string;
  readonly catalogDigest: string;
  readonly pluginCommit: string;
}

export class DatasetPipelineRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly reasons: readonly string[] = [],
  ) {
    super(message);
    this.name = "DatasetPipelineRequestError";
  }
}
```

Implement one request helper:

```typescript
async function pipelineJson(
  path: string,
  devUserId: string,
  method: "GET" | "POST",
  signal?: AbortSignal,
): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method,
    headers: { "X-Dev-User": devUserId },
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw requestError(payload, response.status);
  return payload;
}
```

`requestError` must expose `status`, optional `code`, and `reasons`. For an object detail, display blocker reasons or the stable code with underscores replaced by spaces; do not display its free-form `detail` member because it may contain a host path.

Build page URLs with `URLSearchParams` and encode path IDs with `encodeURIComponent`. Parse every response before mapping it.

Export these exact operation signatures:

```typescript
export async function fetchDatasetPipelineDefinitions(
  devUserId: string,
  page: PipelinePageRequest,
  signal?: AbortSignal,
): Promise<DatasetPipelinePage<DatasetPipelineDefinition>>;

export async function fetchDatasetPipelineRuns(
  devUserId: string,
  page: PipelinePageRequest,
  signal?: AbortSignal,
): Promise<DatasetPipelinePage<DatasetPipelineRun>>;

export async function syncDatasetPipelineCatalog(
  devUserId: string,
): Promise<DatasetCatalogSync>;

export async function startDatasetPipelineRun(
  definitionId: string,
  devUserId: string,
): Promise<DatasetPipelineRun>;

export async function cancelDatasetPipelineRun(
  runId: string,
  devUserId: string,
): Promise<DatasetPipelineRun>;
```

These declarations describe the implemented exported functions; write them as normal functions with bodies rather than separate TypeScript overload declarations.

- [ ] **Step 4: Run client tests, type checking, and commit**

Run:

```bash
cd web && pnpm exec vitest run src/data/dataset-pipeline-client.test.ts
cd web && pnpm type-check
cd web && pnpm eslint src/data/dataset-pipeline-client.ts src/data/dataset-pipeline-client.test.ts
```

Expected: all commands pass.

Commit:

```bash
git add web/src/data/dataset-pipeline-client.ts web/src/data/dataset-pipeline-client.test.ts
git commit -m "feat(117): add dataset pipeline web client"
```

---

### Task 4: Query Gating, Polling, and Mutation Invalidation

**Files:**
- Create: `web/src/data/dataset-pipeline-hooks.ts`
- Create: `web/src/data/dataset-pipeline-hooks.test.tsx`

**Interfaces:**
- Consumes: all five functions and domain types from `dataset-pipeline-client.ts`.
- Produces: `datasetPipelineKeys`, `useDatasetPipelineDefinitions`, `useDatasetPipelineRuns`, `useSyncDatasetCatalog`, `useStartDatasetPipelineRun`, and `useCancelDatasetPipelineRun`.

- [ ] **Step 1: Write failing enabled-gate and polling tests**

Create a QueryClient wrapper with query/mutation retries disabled. Prove `enabled: false` performs no requests, an active page polls at 2 seconds, and a terminal page stops:

```typescript
it("does not fetch either pipeline page when disabled", () => {
  const definitions = vi.spyOn(api, "fetchDatasetPipelineDefinitions");
  const runs = vi.spyOn(api, "fetchDatasetPipelineRuns");
  const { Wrapper } = wrapper();

  renderHook(() => {
    useDatasetPipelineDefinitions("dev-contributor", PAGE, false);
    useDatasetPipelineRuns("dev-contributor", PAGE, false);
  }, { wrapper: Wrapper });

  expect(definitions).not.toHaveBeenCalled();
  expect(runs).not.toHaveBeenCalled();
});

it("polls active runs every two seconds and stops on terminal data", async () => {
  vi.useFakeTimers();
  const runs = vi.spyOn(api, "fetchDatasetPipelineRuns")
    .mockResolvedValueOnce(runPage("running"))
    .mockResolvedValue(runPage("succeeded"));
  const { Wrapper } = wrapper();
  renderHook(() => useDatasetPipelineRuns("dev-admin", PAGE, true), {
    wrapper: Wrapper,
  });

  await vi.waitFor(() => expect(runs).toHaveBeenCalledTimes(1));
  await act(async () => vi.advanceTimersByTimeAsync(2_100));
  await vi.waitFor(() => expect(runs).toHaveBeenCalledTimes(2));
  await act(async () => vi.advanceTimersByTimeAsync(4_000));
  expect(runs).toHaveBeenCalledTimes(2);
  vi.useRealTimers();
});
```

- [ ] **Step 2: Run hook tests and verify the red state**

Run:

```bash
cd web && pnpm exec vitest run src/data/dataset-pipeline-hooks.test.tsx
```

Expected: the hooks module cannot be resolved.

- [ ] **Step 3: Implement queries and active-run polling**

```typescript
export const datasetPipelineKeys = {
  definitions: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "definitions", userId, page] as const,
  runs: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "runs", userId, page] as const,
};

const ACTIVE = new Set<DatasetPipelineRun["status"]>([
  "dispatching", "queued", "running", "cancel_requested",
]);

export function useDatasetPipelineRuns(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  return useQuery({
    queryKey: datasetPipelineKeys.runs(userId, page),
    queryFn: ({ signal }) => fetchDatasetPipelineRuns(userId, page, signal),
    enabled,
    refetchInterval: (query) =>
      query.state.data?.items.some((run) => ACTIVE.has(run.status))
        ? 2_000
        : false,
  });
}
```

Implement definitions analogously without a polling interval.

- [ ] **Step 4: Write failing invalidation tests for sync, start, and cancel**

Use these direct hook calls so each mutation's variable type remains checked:

```typescript
it("invalidates the pages affected by each successful mutation", async () => {
  vi.spyOn(api, "syncDatasetPipelineCatalog").mockResolvedValue(SYNC_REPORT);
  vi.spyOn(api, "startDatasetPipelineRun").mockResolvedValue(run("queued"));
  vi.spyOn(api, "cancelDatasetPipelineRun").mockResolvedValue(
    run("cancel_requested"),
  );
  const { client, Wrapper } = wrapper();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const sync = renderHook(() => useSyncDatasetCatalog("dev-admin"), {
    wrapper: Wrapper,
  });
  const start = renderHook(() => useStartDatasetPipelineRun("dev-admin"), {
    wrapper: Wrapper,
  });
  const cancel = renderHook(() => useCancelDatasetPipelineRun("dev-admin"), {
    wrapper: Wrapper,
  });

  await act(async () => void (await sync.result.current.mutateAsync()));
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: ["dataset-pipelines", "definitions", "dev-admin"],
  });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: ["dataset-pipelines", "runs", "dev-admin"],
  });

  invalidate.mockClear();
  await act(async () => void (await start.result.current.mutateAsync(DEFINITION_ID)));
  expect(invalidate).toHaveBeenCalledTimes(1);
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: ["dataset-pipelines", "runs", "dev-admin"],
  });

  invalidate.mockClear();
  await act(async () => void (await cancel.result.current.mutateAsync(RUN_ID)));
  expect(invalidate).toHaveBeenCalledTimes(1);
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: ["dataset-pipelines", "runs", "dev-admin"],
  });
});

it("invalidates runs when cancellation reports a terminal race", async () => {
  vi.spyOn(api, "cancelDatasetPipelineRun").mockRejectedValue(
    new DatasetPipelineRequestError(
      "pipeline run terminal",
      409,
      "pipeline_run_terminal",
    ),
  );
  const { client, Wrapper } = wrapper();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const mounted = renderHook(
    () => useCancelDatasetPipelineRun("dev-admin"),
    { wrapper: Wrapper },
  );

  await expect(
    act(async () => void (await mounted.result.current.mutateAsync(RUN_ID))),
  ).rejects.toMatchObject({ status: 409 });
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: ["dataset-pipelines", "runs", "dev-admin"],
  });
});
```

Keep the local `run(status)` and `SYNC_REPORT` factories fully populated from the client types.

- [ ] **Step 5: Implement mutation hooks**

Each hook accepts `userId`, calls its client operation, and invalidates in `onSettled` so races and terminal conflicts refresh durable state:

```typescript
export function useCancelDatasetPipelineRun(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (runId: string) => cancelDatasetPipelineRun(runId, userId),
    onSettled: async () => {
      await queryClient.invalidateQueries({
        queryKey: ["dataset-pipelines", "runs", userId],
      });
    },
  });
}
```

Use `onSettled` for all three mutations; sync invalidates both prefixes, while start and cancel invalidate runs.

- [ ] **Step 6: Run hook tests and commit**

Run:

```bash
cd web && pnpm exec vitest run src/data/dataset-pipeline-hooks.test.tsx
cd web && pnpm type-check
cd web && pnpm eslint src/data/dataset-pipeline-hooks.ts src/data/dataset-pipeline-hooks.test.tsx
```

Expected: all commands pass.

Commit:

```bash
git add web/src/data/dataset-pipeline-hooks.ts web/src/data/dataset-pipeline-hooks.test.tsx
git commit -m "feat(117): add dataset pipeline query controls"
```

---

### Task 5: Admin-Only Settings Section Boundary

**Files:**
- Modify: `web/src/app/(app)/settings/page.tsx`
- Modify: `web/src/app/(app)/settings/settings-surface.tsx`
- Create: `web/src/app/(app)/settings/credentials-settings-section.tsx`
- Create: `web/src/app/(app)/settings/settings-surface.test.tsx`

**Interfaces:**
- Consumes: Next App Router `searchParams`, `useIdentity()`, and `capabilities.isAdmin`.
- Produces: `SettingsSurface({ section }: { section: SettingsSection })` and `SettingsSection = "credentials" | "dataset-imports"`.
- Produces: `CredentialsSettingsSection` containing the unchanged vault behavior.
- Temporarily consumes: a mocked `DatasetImports` child; Task 6 replaces the mock with the real surface in component tests.

- [ ] **Step 1: Write failing route-selection and authorization tests**

Mock `@/data/dataset-pipeline-hooks` before importing `SettingsSurface`. Set identities through `identityStore` and render under a QueryClient provider:

```typescript
it("shows dataset imports only to admins", () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const { rerender } = renderSurface("credentials");
  expect(screen.queryByRole("link", { name: "Dataset imports" })).toBeNull();

  identityStore.setIdentity(identityStore.PRESETS.admin);
  rerender(<SettingsSurface section="credentials" />);
  expect(screen.getByRole("link", { name: "Dataset imports" })).toHaveAttribute(
    "href",
    "/settings?section=dataset-imports",
  );
});

it("does not mount pipeline hooks for a crafted non-admin URL", () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  renderSurface("dataset-imports");

  expect(screen.getByText(/not available/i)).toBeInTheDocument();
  expect(useDatasetPipelineDefinitions).not.toHaveBeenCalled();
  expect(useDatasetPipelineRuns).not.toHaveBeenCalled();
});
```

Also assert the credentials link is `/settings`, credentials remains the default, and an admin dataset-import render does not invoke the vault client.

- [ ] **Step 2: Run the Settings tests and verify the red state**

Run:

```bash
cd web && pnpm exec vitest run 'src/app/(app)/settings/settings-surface.test.tsx'
```

Expected: `SettingsSurface` does not accept `section` and has no section links.

- [ ] **Step 3: Parse the query parameter in the server page**

```typescript
import { SettingsSurface, type SettingsSection } from "./settings-surface";

export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}) {
  const requested = (await searchParams).section;
  const section: SettingsSection =
    requested === "dataset-imports" ? "dataset-imports" : "credentials";
  return <SettingsSurface section={section} />;
}
```

- [ ] **Step 4: Extract the existing vault body without changing behavior**

Move the current `useVault` call, explanatory copy, loading/error rendering, and `ModuleHost` panel into:

```typescript
export function CredentialsSettingsSection() {
  const { identity, capabilities } = useIdentity();
  const { resources, actions, isLoading, error } = useVault(identity.userId);

  return (
    <div className="mx-auto max-w-3xl p-4">
      <p className="mb-4 text-[13px] leading-relaxed text-muted">
        Credentials you store here are injected into your runs as environment
        variables and are never written into a bundle, an image, or a
        trajectory. Nothing you store is readable back — not through this page,
        not through the API, and not by an administrator.
      </p>

      {error ? (
        <p className="rounded-[var(--radius)] border border-err bg-err-dim p-3 font-mono text-[12px] text-err">
          Failed to load credentials: {error.message}
        </p>
      ) : isLoading ? (
        <p className="p-3 font-mono text-[11.5px] text-faint">
          loading credentials…
        </p>
      ) : (
        <div className="overflow-hidden rounded-[var(--radius-lg)] border border-border bg-panel">
          <ModuleHost
            layout={settingsLayout}
            slot="main"
            resources={resources}
            actions={actions}
            capabilities={capabilities}
          />
        </div>
      )}
    </div>
  );
}
```

- [ ] **Step 5: Implement the selector and guard before mounting DatasetImports**

Use `Link` with `buttonVariants` for real history/navigation semantics:

```typescript
export type SettingsSection = "credentials" | "dataset-imports";

export function SettingsSurface({ section }: { section: SettingsSection }) {
  const { identity, capabilities } = useIdentity();
  const canViewImports = capabilities.isAdmin;
  return (
    <div className="grid h-full grid-rows-[auto_auto_1fr] overflow-hidden">
      <header className="flex h-[37px] shrink-0 items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="section-label">Settings</span>
        <Chip>SPEC §5.3c · §8.4j</Chip>
        <div className="flex-1" />
        <Chip tone="accent">{identity.displayName}</Chip>
        <span className="font-mono text-[10.5px] text-faint">
          {identity.userId}
        </span>
      </header>
      <nav aria-label="Settings sections" className="flex gap-1 border-b border-border px-4 py-2">
        <Link href="/settings" className={buttonVariants({
          variant: section === "credentials" ? "default" : "ghost",
          size: "sm",
        })}>Credentials</Link>
        {canViewImports ? (
          <Link href="/settings?section=dataset-imports" className={buttonVariants({
            variant: section === "dataset-imports" ? "default" : "ghost",
            size: "sm",
          })}>Dataset imports</Link>
        ) : null}
      </nav>
      <div className="min-h-0 overflow-y-auto">
        {section === "dataset-imports" ? (
          canViewImports ? <DatasetImports /> : <SettingsUnavailable />
        ) : <CredentialsSettingsSection />}
      </div>
    </div>
  );
}
```

`SettingsUnavailable` is a local component with `role="status"` and copy `Dataset imports are not available for this identity.` Crucially, `DatasetImports` appears only in the admin branch; do not mount it with an `enabled` flag for non-admins.

- [ ] **Step 6: Run Settings tests and commit**

Run:

```bash
cd web && pnpm exec vitest run 'src/app/(app)/settings/settings-surface.test.tsx'
cd web && pnpm type-check
cd web && pnpm eslint 'src/app/(app)/settings/page.tsx' 'src/app/(app)/settings/settings-surface.tsx' 'src/app/(app)/settings/credentials-settings-section.tsx'
```

Expected: all commands pass.

Commit:

```bash
git add 'web/src/app/(app)/settings/page.tsx' 'web/src/app/(app)/settings/settings-surface.tsx' 'web/src/app/(app)/settings/credentials-settings-section.tsx' 'web/src/app/(app)/settings/settings-surface.test.tsx'
git commit -m "feat(117): gate dataset imports in settings"
```

---

### Task 6: Dataset Import Operator Surface

**Files:**
- Create: `web/src/app/(app)/settings/dataset-imports.tsx`
- Create: `web/src/app/(app)/settings/dataset-imports.test.tsx`
- Modify: `web/src/app/(app)/settings/settings-surface.test.tsx`

**Interfaces:**
- Consumes: all five hooks from `dataset-pipeline-hooks.ts` and `useIdentity().identity.userId`.
- Produces: `DatasetImports` with explicit sync, paged definitions, paged recent runs, start, cancel, and benchmark navigation.
- Uses: `DEFINITION_PAGE_SIZE = 50`, `RUN_PAGE_SIZE = 25`, and local offsets reset no lower than zero.

- [ ] **Step 1: Write failing component tests for explicit sync and definition rows**

Mock the hook module with stable query and mutation objects. Verify initial render never calls `sync.mutate`, runnable/blocked rows remain visible, and only runnable rows can start:

```typescript
it("loads definitions without synchronizing and keeps blockers visible", async () => {
  const sync = mutation();
  const start = mutation();
  mockDefinitions([
    definition({ catalogDatasetId: "agencybench", readiness: "runnable" }),
    definition({
      catalogDatasetId: "oversize",
      readiness: "blocked",
      blockedReasons: ["resource_limit:max_tasks:25000"],
    }),
  ]);
  mockRuns([]);
  mockMutations({ sync, start });

  renderImports();

  expect(sync.mutate).not.toHaveBeenCalled();
  expect(screen.getByText("resource_limit:max_tasks:25000")).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "Import dataset" })[1]).toBeDisabled();
  await userEvent.click(screen.getAllByRole("button", { name: "Import dataset" })[0]);
  expect(start.mutate).toHaveBeenCalledWith(AGENCY_DEFINITION_ID);
});
```

Add these focused state assertions using the same fully populated definition/run factories:

```typescript
it("renders definition identity, paging, pending import, and queued feedback", () => {
  mockDefinitions(
    [definition({
      catalogDatasetId: "agencybench",
      family: "apex",
      taskCount: 14,
      sourceRevision: "abcdef0123456789",
      adapterVersion: "plugin@1234567890abcdef",
    })],
    { total: 76, limit: 50, offset: 0 },
  );
  mockRuns([]);
  mockMutations({
    start: mutation({
      isPending: true,
      variables: AGENCY_DEFINITION_ID,
      data: run({ status: "queued" }),
    }),
  });

  renderImports();

  expect(screen.getByText("apex")).toBeInTheDocument();
  expect(screen.getByText("14 tasks")).toBeInTheDocument();
  expect(screen.getByText(/abcdef0/)).toBeInTheDocument();
  expect(screen.getByText(/plugin@1234567/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Importing…" })).toBeDisabled();
  expect(screen.getByText(`Run queued: ${RUN_ID}`)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Next" })).toBeEnabled();
});

it.each([
  new DatasetPipelineRequestError(
    "dataset pipeline is blocked",
    409,
    "pipeline_blocked",
    ["resource_limit:max_tasks:25000"],
  ),
  new DatasetPipelineRequestError(
    "service unavailable",
    503,
    "workflow_dispatch_failed",
  ),
])("keeps definitions visible when start fails", (error) => {
  mockDefinitions([definition({ catalogDatasetId: "agencybench" })]);
  mockRuns([]);
  mockMutations({ start: mutation({ error }) });

  renderImports();

  expect(screen.getByText("agencybench")).toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent(error.message);
  for (const reason of error.reasons) {
    expect(screen.getByRole("alert")).toHaveTextContent(reason);
  }
});
```

```typescript
it("keeps catalog controls available while definitions load or fail", () => {
  mockDefinitionsLoading();
  mockRuns([]);
  const mounted = renderImports();
  expect(screen.getByText("loading catalog…")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Sync catalog" })).toBeEnabled();

  mockDefinitionsError(new Error("catalog read failed"));
  mounted.rerender(<DatasetImports />);
  expect(screen.getByRole("alert")).toHaveTextContent("catalog read failed");
  expect(screen.getByRole("button", { name: "Sync catalog" })).toBeEnabled();
});
```

- [ ] **Step 2: Run the component test and verify the red state**

Run:

```bash
cd web && pnpm exec vitest run 'src/app/(app)/settings/dataset-imports.test.tsx' -t 'loads definitions'
```

Expected: the `DatasetImports` module cannot be resolved.

- [ ] **Step 3: Implement catalog controls and definition table**

At component top level, call both page queries with `enabled=true` because the parent has already enforced the admin boundary. Keep page offsets in local state and instantiate sync/start/cancel mutations.

Render the sync panel with this state contract:

```typescript
<Button
  variant="primary"
  disabled={sync.isPending}
  onClick={() => sync.mutate()}
>
  {sync.isPending ? "Syncing catalog…" : "Sync catalog"}
</Button>
{sync.data ? (
  <p role="status">
    {sync.data.active} active · {sync.data.blocked} blocked · catalog {short(sync.data.catalogCommit)} · converter {short(sync.data.pluginCommit)}
  </p>
) : null}
{sync.error ? <InlineError error={sync.error} /> : null}
```

Render a semantic definitions table ordered exactly as received. The import button is disabled when `readiness === "blocked"`, `blockedReasons.length > 0`, or that definition is the pending mutation variable. Render `Previous`/`Next` using `offset`, `limit`, and `total` without fetching all 76 definitions into the browser.

Render durable mutation feedback directly above the table without replacing successfully loaded rows:

```typescript
{start.data ? (
  <p role="status" className="font-mono text-[11px] text-ok">
    Run queued: {start.data.runId}
  </p>
) : null}
{start.error ? <InlineError error={start.error} /> : null}
{cancel.error ? <InlineError error={cancel.error} /> : null}
```

`InlineError` renders `error.message` in a `role="alert"`; when the error is `DatasetPipelineRequestError` with non-empty `reasons`, render each reason in a list under the message.

- [ ] **Step 4: Write failing run-projection and cancellation tests**

Cover all durable display rules in two tests:

```typescript
it("renders durable progress, zero metrics, replay, error, and publication links", () => {
  mockDefinitions([definition({ catalogDatasetId: "agencybench" })]);
  mockRuns([
    run({
      status: "succeeded",
      stage: "complete",
      taskTotal: 0,
      failureTotal: 0,
      logicalBytes: 0,
      uniqueBytes: 0,
      dedupRatio: 0,
      walkSeconds: 0,
      replayVerified: true,
      publicationDatasetId: PUBLICATION_ID,
    }),
    run({
      runId: FAILED_RUN_ID,
      definitionId: MISSING_DEFINITION_ID,
      status: "failed",
      errorCode: "curation_incomplete",
    }),
  ]);

  renderImports();

  expect(screen.getAllByText("0").length).toBeGreaterThan(0);
  expect(screen.getByText("replay verified")).toBeInTheDocument();
  expect(screen.getByText("curation_incomplete")).toBeInTheDocument();
  expect(screen.getByText(MISSING_DEFINITION_ID)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open benchmark" })).toHaveAttribute(
    "href",
    `/benchmarks/${PUBLICATION_ID}`,
  );
});

it("cancels active runs and permits retry only after dispatch failure", async () => {
  const cancel = mutation();
  mockRuns([
    run({ status: "running", stage: "curate" }),
    run({
      runId: RETRY_RUN_ID,
      status: "cancel_requested",
      errorCode: "cancellation_dispatch_failed",
    }),
    run({
      runId: REQUESTED_RUN_ID,
      status: "cancel_requested",
      errorCode: null,
    }),
  ]);
  mockMutations({ cancel });
  renderImports();

  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await userEvent.click(screen.getByRole("button", { name: "Retry cancel" }));
  expect(cancel.mutate).toHaveBeenNthCalledWith(1, RUN_ID);
  expect(cancel.mutate).toHaveBeenNthCalledWith(2, RETRY_RUN_ID);
  expect(screen.getByRole("button", { name: "Cancel requested" })).toBeDisabled();
});
```

Also assert dispatching and queued are cancellable, terminal statuses have no Cancel button, and a pending cancel disables only its matching run.

- [ ] **Step 5: Implement the recent-runs table**

Build a `Map(definitionId -> definition)` and fall back to the UUID. Use null checks, never truthiness, for numeric metrics:

```typescript
function value(value: number | null, suffix = ""): string {
  return value === null ? "—" : `${value}${suffix}`;
}

function cancelLabel(run: DatasetPipelineRun): string | null {
  if (["dispatching", "queued", "running"].includes(run.status)) return "Cancel";
  if (
    run.status === "cancel_requested" &&
    run.errorCode === "cancellation_dispatch_failed"
  ) return "Retry cancel";
  if (run.status === "cancel_requested") return "Cancel requested";
  return null;
}
```

Show status and stage chips, requested time/requester, task/failure totals, logical/unique bytes, dedup ratio, walk/upload seconds, digest, replay state, and error code. Render the benchmark link only when `publicationDatasetId !== null`. Render the Cancel button only for the labels above and disable `Cancel requested` plus the currently pending run.

- [ ] **Step 6: Restore the integration test to real hooks and prove explicit sync**

In `settings-surface.test.tsx`, stop mocking the `DatasetImports` component itself. Mock the client functions and add:

```typescript
it("fetches admin read models but synchronizes only after an explicit click", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  const definitions = vi
    .spyOn(api, "fetchDatasetPipelineDefinitions")
    .mockResolvedValue(definitionPage());
  const runs = vi
    .spyOn(api, "fetchDatasetPipelineRuns")
    .mockResolvedValue(runPage());
  const sync = vi
    .spyOn(api, "syncDatasetPipelineCatalog")
    .mockResolvedValue(SYNC_REPORT);

  renderSurface("dataset-imports");

  await waitFor(() => expect(definitions).toHaveBeenCalledTimes(1));
  expect(runs).toHaveBeenCalledTimes(1);
  expect(sync).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Sync catalog" }));
  await waitFor(() => expect(sync).toHaveBeenCalledTimes(1));
});

it("performs no pipeline operation for a crafted non-admin section", () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const operations = [
    vi.spyOn(api, "fetchDatasetPipelineDefinitions"),
    vi.spyOn(api, "fetchDatasetPipelineRuns"),
    vi.spyOn(api, "syncDatasetPipelineCatalog"),
    vi.spyOn(api, "startDatasetPipelineRun"),
    vi.spyOn(api, "cancelDatasetPipelineRun"),
  ];

  renderSurface("dataset-imports");

  expect(screen.getByText(/not available/i)).toBeInTheDocument();
  for (const operation of operations) expect(operation).not.toHaveBeenCalled();
});
```

- [ ] **Step 7: Run all Settings tests, quality checks, and commit**

Run:

```bash
cd web && pnpm exec vitest run 'src/app/(app)/settings/settings-surface.test.tsx' 'src/app/(app)/settings/dataset-imports.test.tsx'
cd web && pnpm type-check
cd web && pnpm eslint 'src/app/(app)/settings' src/data/dataset-pipeline-client.ts src/data/dataset-pipeline-hooks.ts
```

Expected: all commands pass.

Commit:

```bash
git add 'web/src/app/(app)/settings/dataset-imports.tsx' 'web/src/app/(app)/settings/dataset-imports.test.tsx' 'web/src/app/(app)/settings/settings-surface.test.tsx'
git commit -m "feat(117): add admin dataset import controls"
```

---

### Task 7: Generated Contract and End-to-End Verification

**Files:**
- Modify: `services/api/openapi.json`

**Interfaces:**
- Consumes: completed backend and frontend control plane.
- Produces: checked-in OpenAPI contract and evidence that the admin journey works without regressing credentials or non-admin authorization.

- [ ] **Step 1: Regenerate and inspect the OpenAPI contract**

Run:

```bash
uv run python services/api/scripts/export_openapi.py
uv run python services/api/scripts/export_openapi.py --check
```

Expected: `/dataset-pipelines/runs/{run_id}/cancel` appears as an admin-authenticated `POST`, response `202` references `DatasetPipelineRunRead`, and the second command exits zero.

- [ ] **Step 2: Run ticket-focused backend and web tests**

Run:

```bash
uv run pytest services/api/tests/test_dataset_pipelines_api.py services/api/tests/test_temporal_control.py services/orchestrator/tests/test_dataset_workflow.py services/orchestrator/tests/test_dataset_activities.py -q
cd web && pnpm exec vitest run src/data/dataset-pipeline-client.test.ts src/data/dataset-pipeline-hooks.test.tsx 'src/app/(app)/settings/settings-surface.test.tsx' 'src/app/(app)/settings/dataset-imports.test.tsx'
```

Expected: all focused tests pass.

- [ ] **Step 3: Run repository static and contract gates**

Run from the repository root:

```bash
make contracts lint
```

Expected: uv lock, OpenAPI, Alembic-head, Ruff, formatting, mypy, TypeScript, and ESLint checks all pass.

- [ ] **Step 4: Run the complete web gate**

Run:

```bash
cd web && pnpm check
```

Expected: TypeScript, ESLint, the complete Vitest suite, and the production Next build pass.

- [ ] **Step 5: Run a production-shaped admin browser/API pass with AgencyBench**

Start the existing API, worker, Temporal development server, and web app using the already-authenticated GCS/Postgres environment. In the browser:

1. Switch to admin and open `/settings?section=dataset-imports`.
2. Confirm definitions/runs load but the catalog has not synchronized on page open.
3. Click `Sync catalog` and confirm the report shows 76 active definitions and the current blocked count.
4. Locate `agencybench`, confirm 14 tasks and runnable state, and click `Import dataset` once.
5. Observe queued/running stage changes without reloading.
6. For cancellation verification, start a fresh AgencyBench run only if it does not resolve immediately as a duplicate; click Cancel while active and confirm `cancel_requested` then `cancelled`. Do not manufacture a destructive delay or delete its retained envelope.
7. For a successful or duplicate run, confirm replay verification and open the `/benchmarks/{publication_dataset_id}` link.
8. Switch to contributor, revisit the crafted dataset-import URL, and confirm the unavailable treatment with zero `/dataset-pipelines` network requests.

Record run ID, workflow ID, final status, manifest digest, publication dataset ID, and the browser/network observations in the PR description. Do not place GCS credentials, database URLs, service-account identities, or host paths in the PR.

- [ ] **Step 6: Review the diff, commit the contract, and push PR #88**

Run:

```bash
git diff --check
git status --short
git diff --stat origin/main...HEAD
git add services/api/openapi.json
git commit -m "chore(117): refresh dataset pipeline API contract"
git push origin feat-117-beast-native
```

Expected: no whitespace errors, only ticket 117 files plus the already-reviewed branch changes, and PR #88 updates successfully. If GitHub again refuses to start CI because of billing/spending limits, report that as external infrastructure rather than changing code to chase it. Watch Devin's refreshed review, reply with the fix or a concrete disposition, and resolve every handled thread; do not request an Opus review.
