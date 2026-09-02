import { afterEach, expect, it, vi } from "vitest";

import {
  RUN_GROUP_RETRY_REASONS,
  cancelRunGroup,
  fetchAllRunGroupLineage,
  fetchRunGroupLaneReadiness,
  fetchRunGroupLineage,
  fetchRunGroups,
  retryRunGroupFailures,
  submitRunGroup,
} from "./run-groups-client";

const GROUP_ID = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

afterEach(() => vi.unstubAllGlobals());

it("exposes the complete retained retry reason registry", () => {
  expect(RUN_GROUP_RETRY_REASONS).toEqual([
    "rate_limit",
    "transient_provider_5xx",
    "sandbox_startup_loss",
    "worker_lease_loss",
    "authentication_failure",
    "configuration_failure",
    "schema_failure",
    "task_contract_failure",
  ]);
});

it("reads every retained lineage page for operator retry decisions", async () => {
  const slotIds = [
    "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    "8390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
  ];
  const fetchMock = vi.fn((input: RequestInfo | URL) => {
    const cursor = new URL(String(input)).searchParams.get("cursor");
    const index = cursor === null ? 0 : 1;
    return Promise.resolve(
      new Response(
        JSON.stringify({
          items: [
            {
              slot_id: slotIds[index],
              task_id: TASK_ID,
              task_ordinal: 0,
              target_ordinal: 0,
              sample_ordinal: index,
              attempt_number: 1,
              job_id: JOB_ID,
              predecessor_job_id: null,
              status: "failed",
              reason_code: "rate_limit",
              failure_reason: "gateway_transport",
              operator_retry_reason: "transient_provider_5xx",
              next_attempt_at: null,
              automatic_retry_decision: "retry_count_exhausted",
              automatic_retry_state: "evaluated",
              automatic_retry_error: null,
              automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
              is_current: true,
            },
          ],
          total: 2,
          limit: 1,
          next_cursor: index === 0 ? "page-two" : null,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
  });
  vi.stubGlobal("fetch", fetchMock);

  const lineage = await fetchAllRunGroupLineage("dev-contributor", GROUP_ID);

  expect(lineage.map((execution) => execution.slotId)).toEqual(slotIds);
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(String(fetchMock.mock.calls[1]?.[0])).toContain("cursor=page-two");
});

it("reads one retained run-group lineage page", async () => {
  const replacementJobId = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        items: [
          {
            slot_id: "7390fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
            task_id: TASK_ID,
            task_ordinal: 0,
            target_ordinal: 1,
            sample_ordinal: 2,
            attempt_number: 1,
            job_id: replacementJobId,
            predecessor_job_id: JOB_ID,
            status: "pending",
            reason_code: "rate_limit",
            failure_reason: null,
            operator_retry_reason: null,
            next_attempt_at: "2026-09-01T15:01:00Z",
            automatic_retry_decision: "scheduled",
            automatic_retry_state: "evaluated",
            automatic_retry_error: null,
            automatic_retry_evaluated_at: "2026-09-01T15:00:00Z",
            is_current: true,
          },
        ],
        total: 1,
        limit: 25,
        next_cursor: "lineage-cursor",
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const page = await fetchRunGroupLineage(
    "dev-contributor",
    GROUP_ID,
    { limit: 25, cursor: "previous-cursor" },
  );

  expect(fetchMock).toHaveBeenCalledWith(
    `http://localhost:8000/run-groups/${GROUP_ID}/lineage?limit=25&cursor=previous-cursor`,
    expect.objectContaining({
      headers: { "X-Dev-User": "dev-contributor" },
    }),
  );
  expect(page.items[0]).toMatchObject({
    taskId: TASK_ID,
    targetOrdinal: 1,
    sampleOrdinal: 2,
    attemptNumber: 1,
    jobId: replacementJobId,
    predecessorJobId: JOB_ID,
    status: "pending",
    reasonCode: "rate_limit",
    failureReason: null,
    operatorRetryReason: null,
    automaticRetryState: "evaluated",
    isCurrent: true,
  });
  expect(page.nextCursor).toBe("lineage-cursor");
});

it("reads one benchmark run-group page through the principal boundary", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        items: [
          {
            group_id: GROUP_ID,
            dataset_id: DATASET_ID,
            dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
            task_set_digest: `sha256:${"b".repeat(64)}`,
            selected_task_count: 1,
            total_task_count: 1,
            target_count: 1,
            n_attempts: 4,
            planned_trial_count: 4,
            submitted_by: "dev-contributor",
            created_at: "2026-08-31T15:00:00Z",
            environment: "gcpbatch",
            targets: [{ harness: "grok-build", model_name: "openrouter/acme/model" }],
            children: [{ task_id: TASK_ID, job_id: JOB_ID, status: "running" }],
            progress: {
              queued_count: 0,
              running_count: 1,
              terminal_count: 0,
              succeeded_count: 0,
              failed_count: 0,
              cancelled_count: 0,
            },
            attempts: {
              complete_count: 0,
              scored_count: 0,
              void_count: 0,
              unscored_count: 0,
              total_count: 4,
            },
            elapsed_seconds: null,
            cost_usd: null,
            harbor_aggregates: [],
          },
        ],
        total: 1,
        limit: 25,
        offset: 0,
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const page = await fetchRunGroups("dev-contributor", DATASET_ID, {
    limit: 25,
  });

  expect(String(fetchMock.mock.calls[0]?.[0])).toContain(
    `/run-groups?dataset_id=${DATASET_ID}&limit=25&offset=0`,
  );
  expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({
    headers: { "X-Dev-User": "dev-contributor" },
  });
  expect(page.items[0]).toMatchObject({
    groupId: GROUP_ID,
    selectedTaskCount: 1,
    plannedTrialCount: 4,
    environment: "gcpbatch",
    targets: [{ harness: "grok-build", modelName: "openrouter/acme/model" }],
    children: [{ taskId: TASK_ID, jobId: JOB_ID, status: "running" }],
    progress: { runningCount: 1, terminalCount: 0 },
  });
});

it("submits the launch selection and rounds through the run-groups contract", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        group_id: GROUP_ID,
        dataset_id: DATASET_ID,
        dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
        task_set_digest: `sha256:${"b".repeat(64)}`,
        selected_task_count: 1,
        total_task_count: 1,
        target_count: 1,
        n_attempts: 4,
        planned_trial_count: 4,
        submitted_by: "dev-contributor",
        created_at: "2026-08-31T15:00:00Z",
        environment: "docker",
        targets: [{ harness: "aider", model_name: "openrouter/vendor/model" }],
        children: [],
        progress: {
          queued_count: 1,
          running_count: 0,
          terminal_count: 0,
          succeeded_count: 0,
          failed_count: 0,
          cancelled_count: 0,
        },
        attempts: {
          complete_count: 0,
          scored_count: 0,
          void_count: 0,
          unscored_count: 0,
          total_count: 4,
        },
        elapsed_seconds: null,
        cost_usd: null,
        harbor_aggregates: [],
      }),
      { status: 202, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const group = await submitRunGroup(
    {
      datasetId: DATASET_ID,
      selection: { mode: "subset", taskIds: [TASK_ID] },
      idempotencyKey: "stable-browser-intent",
      run: {
        targets: [{ harness: "aider", providerModelId: "vendor/model" }],
        credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        nAttempts: 4,
        sandbox: "docker",
      },
    },
    "dev-contributor",
  );

  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(url).toBe("http://localhost:8000/run-groups");
  expect(init.headers).toMatchObject({ "X-Dev-User": "dev-contributor" });
  expect(JSON.parse(init.body as string)).toEqual({
    dataset_id: DATASET_ID,
    selection: { mode: "subset", task_ids: [TASK_ID] },
    idempotency_key: "stable-browser-intent",
    run: {
      targets: [{ harness: "aider", provider_model_id: "vendor/model" }],
      credential_id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      n_attempts: 4,
      sandbox: { provider: "docker" },
    },
  });
  expect(group).toMatchObject({ groupId: GROUP_ID, nAttempts: 4 });
});

it("reads server-owned readiness for both execution lanes", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        docker: { ready: false, reason: "Docker daemon is not running" },
        gcpbatch: { ready: true, reason: null },
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const readiness = await fetchRunGroupLaneReadiness("dev-contributor");

  expect(fetchMock).toHaveBeenCalledWith(
    "http://localhost:8000/run-groups/readiness",
    { headers: { "X-Dev-User": "dev-contributor" }, signal: undefined },
  );
  expect(readiness).toEqual({
    docker: { ready: false, reason: "Docker daemon is not running" },
    gcpbatch: { ready: true, reason: null },
  });
});

it("reports FastAPI validation details for a rejected launch", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: [
            { loc: ["body", "selection", "task_ids"], msg: "List should have at least 1 item" },
          ],
        }),
        { status: 422, headers: { "content-type": "application/json" } },
      ),
    ),
  );

  await expect(
    submitRunGroup(
      {
        datasetId: DATASET_ID,
        selection: { mode: "subset", taskIds: [] },
        idempotencyKey: "invalid-browser-intent",
        run: { agents: ["codex"], nAttempts: 1, sandbox: "docker" },
      },
      "dev-contributor",
    ),
  ).rejects.toThrow("List should have at least 1 item");
});

it("requests cancellation through the owner-scoped group boundary", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        group_id: GROUP_ID,
        dataset_id: DATASET_ID,
        dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
        task_set_digest: `sha256:${"b".repeat(64)}`,
        selected_task_count: 1,
        total_task_count: null,
        target_count: 1,
        n_attempts: 4,
        planned_trial_count: 4,
        submitted_by: "dev-contributor",
        created_at: "2026-08-31T15:00:00Z",
        environment: "docker",
        targets: [{ harness: "nop", model_name: null }],
        children: [{ task_id: TASK_ID, job_id: JOB_ID, status: "running" }],
        progress: {
          queued_count: 0,
          running_count: 1,
          terminal_count: 0,
          succeeded_count: 0,
          failed_count: 0,
          cancelled_count: 0,
        },
        attempts: {
          complete_count: 0,
          scored_count: 0,
          void_count: 0,
          unscored_count: 0,
          total_count: 4,
        },
        elapsed_seconds: null,
        cost_usd: null,
        harbor_aggregates: [],
      }),
      { status: 202, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const group = await cancelRunGroup(GROUP_ID, "dev-contributor");

  expect(fetchMock).toHaveBeenCalledWith(
    `http://localhost:8000/run-groups/${GROUP_ID}/cancel`,
    {
      method: "POST",
      headers: { "X-Dev-User": "dev-contributor" },
    },
  );
  expect(group).toMatchObject({ groupId: GROUP_ID, totalTaskCount: null });
});

it("retries failed group slots through the operator boundary and retains response evidence", async () => {
  const replacementJobId = "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        group_id: GROUP_ID,
        affected_count: 3,
        created_count: 2,
        skipped_count: 1,
        replayed: false,
        replacement_job_ids: [replacementJobId],
      }),
      { status: 202, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const result = await retryRunGroupFailures(
    GROUP_ID,
    "dev-contributor",
    {
      idempotencyKey: "stable-retry-intent",
      reasonCodes: ["sandbox_startup_loss", "rate_limit"],
      maxReplacements: 3,
      spendCeilingUsd: "2.50",
    },
  );

  expect(fetchMock).toHaveBeenCalledWith(
    `http://localhost:8000/run-groups/${GROUP_ID}/retry`,
    {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "X-Dev-User": "dev-contributor",
      },
      body: JSON.stringify({
        idempotency_key: "stable-retry-intent",
        reason_codes: ["sandbox_startup_loss", "rate_limit"],
        max_replacements: 3,
        spend_ceiling_usd: "2.50",
      }),
    },
  );
  expect(result).toEqual({
    groupId: GROUP_ID,
    affectedCount: 3,
    createdCount: 2,
    skippedCount: 1,
    replayed: false,
    replacementJobIds: [replacementJobId],
  });
});
