import { readFileSync } from "node:fs";

import { afterEach, expect, expectTypeOf, it, vi } from "vitest";

import { ApiRequestError, HarnessVersionRequestError } from "./client";
import {
  OPERATOR_RUN_GROUP_RETRY_REASONS,
  RUN_GROUP_RETRY_REASONS,
  cancelRunGroup,
  customBenchmarkSource,
  datasetSource,
  fetchRunGroupCohort,
  fetchRunGroupLaneReadiness,
  fetchRunGroupLineage,
  fetchRunGroupRetryState,
  fetchRunGroups,
  fromStoredSummary,
  fromWire,
  groupWireSchema,
  hasAnalyzableSlots,
  rerunRunGroup,
  retryRunGroupFailures,
  runBody,
  sourceHref,
  storedNewerVersions,
  submitComparison,
  submitRunGroup,
  type RunGroup,
  type RunGroupChild,
  type RunGroupProgress,
  type SubmitRunGroupInput,
} from "./run-groups-client";
import { apiUrl } from "./test-support";

const GROUP_ID = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

afterEach(() => vi.unstubAllGlobals());

it("keeps team seat gateway choices aligned with the API", () => {
  type Lineup = NonNullable<SubmitRunGroupInput["run"]["teamLineup"]>;
  type Seat = NonNullable<Lineup["seats"]>[string];
  expectTypeOf<Seat["gateway"]>().toEqualTypeOf<"litellm" | undefined>();
});

it("names exactly the operator retry reasons the API contract declares", () => {
  // Review finding 11 (445): the generated contract, not a second hand-kept list,
  // is what this list is held to; the API side is held to ge-core the same way.
  const contract = JSON.parse(
    readFileSync("../services/api/openapi.json", "utf8"),
  ) as { components: { schemas: Record<string, { enum?: string[] }> } };
  const { OperatorRetryReason, SystemErrorKind } = contract.components.schemas;
  expect([...OPERATOR_RUN_GROUP_RETRY_REASONS]).toEqual(OperatorRetryReason.enum);
  expect([...RUN_GROUP_RETRY_REASONS]).toEqual(SystemErrorKind.enum);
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
            // The version this job ran was deleted, which clears its task.
            job_task_id: null,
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
    GROUP_ID,
    { limit: 25, cursor: "previous-cursor" },
  );

  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/lineage?limit=25&cursor=previous-cursor`),
    { signal: undefined },
  );
  expect(page.items[0]).toMatchObject({
    taskId: TASK_ID,
    targetOrdinal: 1,
    sampleOrdinal: 2,
    attemptNumber: 1,
    jobId: replacementJobId,
    jobTaskId: null,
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

it("reads graded pooled cohort membership through the owner boundary", async () => {
  const otherGroupId = "73e9790c-66c5-489b-90de-09fe18ed07fa";
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        comparison_fingerprint: {
          version: "ge.comparison-fingerprint/v1",
          digest: `sha256:${"c".repeat(64)}`,
        },
        contributor_count: 2,
        run_count: 3,
        limit: 25,
        offset: 0,
        members: [
          {
            group_id: GROUP_ID,
            submitted_by: "dev-contributor",
            created_at: "2026-09-02T15:00:00Z",
          },
          {
            group_id: otherGroupId,
            submitted_by: "another-contributor",
            created_at: "2026-09-02T16:00:00Z",
          },
        ],
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  await expect(
    fetchRunGroupCohort(GROUP_ID, { limit: 25 }),
  ).resolves.toMatchObject({
    fingerprint: {
      version: "ge.comparison-fingerprint/v1",
      digest: `sha256:${"c".repeat(64)}`,
    },
    contributorCount: 2,
    runCount: 3,
    members: [
      { groupId: GROUP_ID, submittedBy: "dev-contributor" },
      { groupId: otherGroupId, submittedBy: "another-contributor" },
    ],
  });
  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/cohort?limit=25&offset=0&include_ineligible=true`),
    { signal: undefined },
  );
});

it.each([
  "run group has no frozen comparison fingerprint",
  "Not comparable: every run must finish with a graded result.",
])("reads a reason-only ineligible cohort: %s", async (reason) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ ineligible_reason: reason }), { status: 200 }),
  ));
  await expect(fetchRunGroupCohort(GROUP_ID)).resolves.toEqual({ ineligibleReason: reason });
});

it("rejects ambiguous or malformed ineligible cohort responses", async () => {
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ ineligible_reason: "reason", run_count: 1 })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ineligible_reason: 42 })));
  vi.stubGlobal("fetch", fetchMock);
  await expect(fetchRunGroupCohort(GROUP_ID)).rejects.toThrow();
  await expect(fetchRunGroupCohort(GROUP_ID)).rejects.toThrow();
});

it("keeps access refusals as typed errors", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ detail: "refused" }), { status: 403 }),
  ));
  await expect(fetchRunGroupCohort(GROUP_ID)).rejects.toMatchObject({
    name: "ApiRequestError", status: 403, message: "refused",
  } satisfies Partial<ApiRequestError>);
});

it("reads a finished group the cohort does not count as a state, and throws on a failure", async () => {
  const reason = "Not comparable: every run must finish with a graded result.";
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: reason }), {
        status: 409,
        headers: { "content-type": "application/json" },
      }),
    )
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "database unavailable" }), {
        status: 500,
        headers: { "content-type": "application/json" },
      }),
    );
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchRunGroupCohort(GROUP_ID)).resolves.toEqual({
    ineligibleReason: reason,
  });
  await expect(fetchRunGroupCohort(GROUP_ID)).rejects.toThrow("database unavailable");
});

it("reads the compact server-owned retry state without walking lineage", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        can_run_again: false,
        active_count: 0,
        pending_count: 2,
        retryable_count: 3,
        unavailable_count: 4,
        recoverable_count: 2,
        retryable_estimated_usd: "4.5",
        regradable_count: 1,
        regrade_skipped_details: { "retained source agent outcome is unavailable": 2 },
        regrade_on_newest: true,
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  await expect(
    fetchRunGroupRetryState(GROUP_ID),
  ).resolves.toEqual({
    activeCount: 0,
    pendingCount: 2,
    canRunAgain: false,
    retryableCount: 3,
    unavailableCount: 4,
    recoverableCount: 2,
    retryableEstimatedUsd: "4.5",
    regradableCount: 1,
    regradeSkippedDetails: { "retained source agent outcome is unavailable": 2 },
    regradeOnNewest: true,
    voidRerunCount: 0,
    newerVersionTaskIds: [],
  });
  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/retry-state`),
    { signal: undefined },
  );
});

it("reads which failed tasks have a newer version", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        active_count: 0,
        pending_count: 0,
        retryable_count: 3,
        unavailable_count: 0,
        newer_version_task_ids: [TASK_ID, JOB_ID],
      }),
    ),
  );

  await expect(fetchRunGroupRetryState(GROUP_ID)).resolves.toMatchObject({
    newerVersionTaskIds: [TASK_ID, JOB_ID],
  });
});

it("sends a rerun's scope only when one is given", async () => {
  const fetchMock = vi.fn(() =>
    Promise.resolve(Response.json(groupWire(), { status: 202 })),
  );
  vi.stubGlobal("fetch", fetchMock);

  await rerunRunGroup(GROUP_ID, "again");
  await rerunRunGroup(GROUP_ID, "latest", "newer_versions");

  const bodies = fetchMock.mock.calls.map((call) =>
    JSON.parse(String((call as unknown as [string, RequestInit])[1].body)),
  );
  expect(bodies).toEqual([
    { idempotency_key: "again" },
    { idempotency_key: "latest", scope: "newer_versions" },
  ]);
  expect(String((fetchMock.mock.calls[1] as unknown as [string])[0])).toBe(
    apiUrl(`/run-groups/${GROUP_ID}/rerun`),
  );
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
            comparison_fingerprint: null,
            selected_task_count: 1,
            total_task_count: 1,
            target_count: 1,
            n_attempts: 4,
            planned_trial_count: 4,
            submitted_by: "dev-contributor",
            created_at: "2026-08-31T15:00:00Z",
            environment: "gcpbatch",
            trial_data_visible: true,
            targets: [{ harness: "grok-build", model_name: "openrouter/acme/model" }],
            children: [{ task_id: TASK_ID, task_name: "org/historical-task", task_version: 4, draft_revision_sequence: 3, job_id: JOB_ID, status: "running" }],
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

  const page = await fetchRunGroups(datasetSource(DATASET_ID), {
    limit: 25,
  });

  expect(String(fetchMock.mock.calls[0]?.[0])).toContain(
    `/run-groups?dataset_id=${DATASET_ID}&limit=25&offset=0`,
  );
  expect(fetchMock.mock.calls[0]?.[1]).toEqual({ signal: undefined });
  expect(page.items[0]).toMatchObject({
    groupId: GROUP_ID,
    selectedTaskCount: 1,
    plannedTrialCount: 4,
    environment: "gcpbatch",
    targets: [{ harness: "grok-build", modelName: "openrouter/acme/model" }],
    children: [{ taskId: TASK_ID, taskName: "org/historical-task", taskVersion: 4, draftRevisionSequence: 3, jobId: JOB_ID, currentJobId: null, status: "running" }],
    progress: { runningCount: 1, terminalCount: 0 },
  });
});

it("reads a target's frozen harness version, null for an unpinned target", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          items: [
            {
              group_id: GROUP_ID,
              dataset_id: DATASET_ID,
              dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
              task_set_digest: `sha256:${"b".repeat(64)}`,
              comparison_fingerprint: null,
              selected_task_count: 1,
              total_task_count: 1,
              target_count: 2,
              n_attempts: 1,
              planned_trial_count: 2,
              submitted_by: "dev-contributor",
              created_at: "2026-08-31T15:00:00Z",
              environment: "gcpbatch",
              targets: [
                { harness: "claude-code", model_name: "anthropic/claude-sonnet-5", harness_version: "2.1.280" },
                { harness: "aider", model_name: "openrouter/acme/model", harness_version: null },
              ],
              children: [],
              progress: {
                queued_count: 0,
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
                total_count: 2,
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
    ),
  );

  const page = await fetchRunGroups(datasetSource(DATASET_ID), { limit: 25 });

  expect(page.items[0]?.targets).toMatchObject([
    { harness: "claude-code", harnessVersion: "2.1.280" },
    { harness: "aider", harnessVersion: null },
  ]);
});

it("rejects a run-group response that omits the server fingerprint field", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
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
              n_attempts: 1,
              planned_trial_count: 1,
              submitted_by: "dev-contributor",
              created_at: "2026-09-02T15:00:00Z",
              environment: "docker",
              targets: [],
              children: [],
              progress: {
                queued_count: 0,
                running_count: 0,
                terminal_count: 1,
                succeeded_count: 1,
                failed_count: 0,
                cancelled_count: 0,
              },
              attempts: {
                complete_count: 1,
                scored_count: 1,
                void_count: 0,
                unscored_count: 0,
                total_count: 1,
              },
              elapsed_seconds: 1,
              cost_usd: 0,
              harbor_aggregates: [],
            },
          ],
          total: 1,
          limit: 50,
          offset: 0,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    ),
  );

  await expect(fetchRunGroups(datasetSource(DATASET_ID))).rejects.toThrow(
    "comparison_fingerprint",
  );
});

it("submits the launch selection and rounds through the run-groups contract", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        group_id: GROUP_ID,
        dataset_id: DATASET_ID,
        dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
        task_set_digest: `sha256:${"b".repeat(64)}`,
        comparison_fingerprint: null,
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

  const group = await submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "subset", taskIds: [TASK_ID] },
    idempotencyKey: "stable-browser-intent",
    run: {
      targets: [{ harness: "aider", providerModelId: "vendor/model" }],
      credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      nAttempts: 4,
      sandbox: "docker",
    },
  });

  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(url).toBe(apiUrl("/run-groups"));
  expect(init.headers).toMatchObject({ "content-type": "application/json" });
  expect(JSON.parse(init.body as string)).toEqual({
    dataset_id: DATASET_ID,
    selection: { mode: "subset", task_ids: [TASK_ID] },
    idempotency_key: "stable-browser-intent",
    run: {
      targets: [{ harness: "aider", provider_model_id: "vendor/model" }],
      credential_id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      n_attempts: 4,
      automatic_retry: { max_retries: 1 },
      sandbox: { provider: "docker" },
    },
  });
  expect(group).toMatchObject({ groupId: GROUP_ID, nAttempts: 4 });
});

it("names the gcpbatch boot disk on the run sandbox (ticket 415)", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        group_id: GROUP_ID,
        dataset_id: DATASET_ID,
        dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
        task_set_digest: `sha256:${"b".repeat(64)}`,
        comparison_fingerprint: null,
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

  const group = await submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "subset", taskIds: [TASK_ID] },
    idempotencyKey: "stable-browser-intent",
    run: {
      targets: [{ harness: "aider", providerModelId: "vendor/model" }],
      credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      nAttempts: 4,
      sandbox: "gcpbatch",
      sandboxDiskGb: 80,
    },
  });

  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(url).toBe(apiUrl("/run-groups"));
  expect(init.headers).toMatchObject({ "content-type": "application/json" });
  expect(JSON.parse(init.body as string)).toEqual({
    dataset_id: DATASET_ID,
    selection: { mode: "subset", task_ids: [TASK_ID] },
    idempotency_key: "stable-browser-intent",
    run: {
      targets: [{ harness: "aider", provider_model_id: "vendor/model" }],
      credential_id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      n_attempts: 4,
      automatic_retry: { max_retries: 1 },
      sandbox: { provider: "gcpbatch", disk_gb: 80 },
    },
  });
  expect(group).toMatchObject({ groupId: GROUP_ID, nAttempts: 4 });
});

it("names the VM provisioning on the run sandbox only when picked", () => {
  const run = { nAttempts: 1, sandbox: "gcpbatch" };
  expect(runBody(run).sandbox).toEqual({ provider: "gcpbatch" });
  expect(runBody({ ...run, sandboxProvisioningModel: "SPOT" }).sandbox)
    .toEqual({ provider: "gcpbatch", provisioning_model: "SPOT" });
});

it("sends launch options as agent_options on a run group launch (layer 3)", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        group_id: GROUP_ID,
        dataset_id: DATASET_ID,
        dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
        task_set_digest: `sha256:${"b".repeat(64)}`,
        comparison_fingerprint: null,
        selected_task_count: 1,
        total_task_count: 1,
        target_count: 1,
        n_attempts: 1,
        planned_trial_count: 1,
        submitted_by: "dev-contributor",
        created_at: "2026-09-14T12:00:00Z",
        environment: "docker",
        targets: [{ harness: "codex", model_name: "openai/gpt-6" }],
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
          total_count: 1,
        },
        elapsed_seconds: null,
        cost_usd: null,
        harbor_aggregates: [],
      }),
      { status: 202, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  await submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "all" },
    idempotencyKey: "effort-intent",
    run: {
      agents: ["codex"],
      models: ["openai/gpt-6"],
      agentOptions: { reasoning_effort: "xhigh" },
      credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      nAttempts: 1,
      sandbox: "docker",
    },
  });

  const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(JSON.parse(init.body as string).run).toEqual({
    agents: ["codex"],
    models: ["openai/gpt-6"],
    agent_options: { reasoning_effort: "xhigh" },
    credential_id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
    n_attempts: 1,
    automatic_retry: { max_retries: 1 },
    sandbox: { provider: "docker" },
  });
});

/** Wire shape of RunGroupRead (services/api/src/ge_api/schemas.py). */
function groupWire(extra: Record<string, unknown> = {}) {
  return {
      group_id: GROUP_ID,
      dataset_id: DATASET_ID,
      dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
      task_set_digest: `sha256:${"b".repeat(64)}`,
      comparison_fingerprint: null,
      selected_task_count: 1,
      total_task_count: 1,
      target_count: 1,
      n_attempts: 1,
      planned_trial_count: 1,
      submitted_by: "dev-contributor",
      created_at: "2026-09-23T12:00:00Z",
      environment: "docker",
      trial_data_visible: true,
      targets: [
        { harness: "codex", model_name: "openai/gpt-6", harness_version: "0.155.0" },
      ],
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
        total_count: 1,
      },
      elapsed_seconds: null,
      cost_usd: null,
      harbor_aggregates: [],
  
    ...extra,
  };
}

it("writes a team lineup and reads its public seat summary", async () => {
  const fetchMock = vi.fn().mockResolvedValue(Response.json(groupWire({ targets: [{
    harness: "team-harness", model_name: null, lineup_digest: "sha256:abc",
    seat_summary: [{ seat_name: "lead", role: "lead", cli: "codex", model: "gpt", reasoning: null,
      harness_version: null, gateway: null, is_scripted: false }],
  }] }), { status: 202 }));
  vi.stubGlobal("fetch", fetchMock);
  const group = await submitRunGroup({
    source: datasetSource(DATASET_ID), selection: { mode: "subset", taskIds: [TASK_ID] }, idempotencyKey: "team-intent",
    run: { teamLineup: { seats: { lead: { harness: "codex", credential_id: GROUP_ID } } },
      nAttempts: 2, maxConcurrency: 3, sandbox: "docker" },
  });
  const body = JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string);
  expect(body.run).toEqual({ team_lineup: { seats: { lead: { harness: "codex", credential_id: GROUP_ID } } },
    n_attempts: 2, max_concurrency: 3, automatic_retry: { max_retries: 1 }, sandbox: { provider: "docker" } });
  expect(group.targets[0]).toMatchObject({ lineupDigest: "sha256:abc", seatSummary: [{ seatName: "lead", cli: "codex" }] });
});

async function readBack(extra: Record<string, unknown>) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(JSON.stringify(groupWire(extra)), {
        status: 202,
        headers: { "content-type": "application/json" },
      }),
    ),
  );
  return submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "all" },
    idempotencyKey: "read-back",
    run: { agents: ["codex"], nAttempts: 1, sandbox: "docker" },
  });
}

it("sends each agent's compaction choice only when a card is switched on", async () => {
  const fetchMock = vi.fn().mockImplementation(
    async () =>
      new Response(JSON.stringify(groupWire()), {
        status: 202,
        headers: { "content-type": "application/json" },
      }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const run = {
    targets: [{ harness: "goose", providerModelId: "sh-0123abcd-qwen" }],
    gateway: "litellm" as const,
    nAttempts: 1,
    sandbox: "docker" as const,
  };

  await submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "all" },
    idempotencyKey: "compaction-on",
    run: { ...run, compaction: { goose: true } },
  });
  await submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "all" },
    idempotencyKey: "compaction-default",
    run,
  });

  const bodies = fetchMock.mock.calls.map(([, init]) =>
    JSON.parse((init as RequestInit).body as string),
  );
  expect(bodies[0].run.compaction).toEqual({ goose: true });
  expect(bodies[1].run).not.toHaveProperty("compaction");
});

it("preserves a selected package with default flags and no bindings", async () => {
  const post = vi.fn().mockResolvedValue(Response.json(groupWire(), { status: 202 }));
  vi.stubGlobal("fetch", post);
  await submitRunGroup({
    source: datasetSource(DATASET_ID),
    selection: { mode: "subset", taskIds: [TASK_ID] },
    idempotencyKey: "package-default",
    packages: { [TASK_ID]: {} },
    run: { agents: ["team-harness"], nAttempts: 1, sandbox: "gcpbatch" },
  });
  const body = JSON.parse(post.mock.calls[0][1].body);
  expect(body.run.start_sh).toEqual({ [TASK_ID]: {} });
});

it("keeps package invocations out of comparison and shared run inputs", () => {
  type ComparisonRun = Parameters<typeof submitComparison>[0]["runs"][number];
  expectTypeOf<ComparisonRun>().not.toHaveProperty("packages");
  expectTypeOf<Parameters<typeof runBody>[0]>().not.toHaveProperty("packages");
});

it("sends harness version picks, and a comparison as one request (PR 499)", async () => {
  const response = groupWire();
  const comparisonId = "9f7c1e2a-0000-4000-8000-000000000001";
  const fetchMock = vi.fn().mockImplementation(
    async (url: string) =>
      new Response(
        JSON.stringify(
          url.endsWith("/comparisons")
            ? // Wire shape of RunGroupComparisonRead (routers/run_groups.py).
              { comparison_id: comparisonId, groups: [response, response] }
            : response,
        ),
        { status: 202, headers: { "content-type": "application/json" } },
      ),
  );
  vi.stubGlobal("fetch", fetchMock);
  const base = {
    source: datasetSource(DATASET_ID),
    selection: { mode: "all" } as const,
    run: { agents: ["codex"], models: ["openai/gpt-6"], nAttempts: 1, sandbox: "docker" as const },
  };

  await submitRunGroup({
    ...base,
    idempotencyKey: "version-pick",
    run: { ...base.run, harnessVersions: { codex: "0.155.0" } },
  });
  await submitRunGroup({ ...base, idempotencyKey: "no-pick", run: { ...base.run, harnessVersions: {} } });
  const compared = await submitComparison({
    source: datasetSource(DATASET_ID),
    selection: base.selection,
    idempotencyKey: "compare",
    runs: [base.run, { ...base.run, harnessVersions: { codex: "0.155.0" } }],
  });

  const [picked, unpicked, comparison] = fetchMock.mock.calls.map(([, init]) =>
    JSON.parse((init as RequestInit).body as string),
  );
  expect(picked).not.toHaveProperty("comparison_id");
  expect(picked.run.harness_versions).toEqual({ codex: "0.155.0" });
  expect(unpicked.run).not.toHaveProperty("harness_versions");
  expect(fetchMock.mock.calls[2]?.[0]).toBe(apiUrl("/run-groups/comparisons"));
  expect(comparison).toEqual({
    dataset_id: DATASET_ID,
    selection: { mode: "all" },
    idempotency_key: "compare",
    runs: [unpicked.run, picked.run],
  });
  expect(compared.comparisonId).toBe(comparisonId);
  expect(compared.groups).toHaveLength(2);
});

it(
  "preserves the run index from an HTTP 409 version comparison refusal",
  /** The client error keeps the server's one-based comparison run index. */
  async () => {
    const detail = "Codex release 0.155.0 is unavailable for comparison run 2.";
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
      detail,
      harness_version_refusal: {
        code: "uncataloged_harness_version",
        harness: "codex",
        version: "0.155.0",
        comparison_run: 2,
      },
    }, { status: 409 })));
    const run = { agents: ["codex"], models: ["openai/gpt-6"], nAttempts: 1, sandbox: "docker" as const };

    await expect(submitComparison({
      source: datasetSource(DATASET_ID),
      selection: { mode: "all" },
      idempotencyKey: "refused-comparison",
      runs: [run, { ...run, harnessVersions: { codex: "0.155.0" } }],
    })).rejects.toMatchObject({
      constructor: HarnessVersionRequestError,
      message: detail,
      status: 409,
      refusal: { harness: "codex", version: "0.155.0", comparisonRun: 2 },
    });
  },
);

it("keeps a group's comparison id when reading it back (code review, PR 499)", async () => {
  const comparisonId = "9f7c1e2a-0000-4000-8000-000000000002";
  const linked = await readBack({ comparison_id: comparisonId });
  const unlinked = await readBack({ comparison_id: null });

  expect(linked.comparisonId).toBe(comparisonId);
  expect(unlinked.comparisonId).toBeNull();
});

it("reads the server's execution-lane registry with readiness", async () => {
  // Wire shape from RunGroupLaneReadinessRead (routers/run_groups.py).
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        lanes: [
          {
            provider: "docker",
            label: "Local Docker",
            description: "this worker (docker or gke)",
            accepts_drafts: true,
            supports_team_harness: false,
            ready: false,
            reason: "Docker daemon is not running",
          },
          {
            provider: "gcpbatch",
            label: "GCP Batch",
            description: "GCP Batch (private VM pair)",
            accepts_drafts: true,
            sizes_boot_disk: true,
            takes_provisioning_model: true,
            supports_team_harness: true,
            ready: true,
            reason: null,
          },
        ],
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const readiness = await fetchRunGroupLaneReadiness();

  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl("/run-groups/readiness"),
    { signal: undefined },
  );
  expect(readiness).toEqual({
    lanes: [
      {
        provider: "docker",
        label: "Local Docker",
        description: "this worker (docker or gke)",
        canPrepare: false,
        acceptsDrafts: true,
        sizesBootDisk: false,
        takesProvisioningModel: false,
        supportsTeamHarness: false,
        ready: false,
        reason: "Docker daemon is not running",
      },
      {
        provider: "gcpbatch",
        label: "GCP Batch",
        description: "GCP Batch (private VM pair)",
        acceptsDrafts: true,
        sizesBootDisk: true,
        takesProvisioningModel: true,
        supportsTeamHarness: true,
        canPrepare: false,
        ready: true,
        reason: null,
      },
    ],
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
    submitRunGroup({
      source: datasetSource(DATASET_ID),
      selection: { mode: "subset", taskIds: [] },
      idempotencyKey: "invalid-browser-intent",
      run: { agents: ["codex"], nAttempts: 1, sandbox: "docker" },
    }),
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
        comparison_fingerprint: null,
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

  const group = await cancelRunGroup(GROUP_ID);

  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/cancel`),
    { method: "POST" },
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
        skipped_reasons: { refused: 1 },
        skipped_details: { "docker refused at retry: image(s) 'env:1'": 1 },
      }),
      { status: 202, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const result = await retryRunGroupFailures(
    GROUP_ID,
    {
      idempotencyKey: "stable-retry-intent",
      reasonCodes: ["sandbox_startup_loss", "rate_limit"],
      maxReplacements: 3,
    },
  );

  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}/retry`),
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        idempotency_key: "stable-retry-intent",
        reason_codes: ["sandbox_startup_loss", "rate_limit"],
        max_replacements: 3,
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
    skippedReasons: { refused: 1 },
    skippedDetails: { "docker refused at retry: image(s) 'env:1'": 1 },
  });
});

it("sends a regrade as its own action and a rerun with no action at all", async () => {
  const fetchMock = vi.fn(() =>
    Promise.resolve(
      new Response(
        JSON.stringify({
          group_id: GROUP_ID,
          affected_count: 1,
          created_count: 1,
          skipped_count: 0,
          replayed: false,
          replacement_job_ids: [],
        }),
        { status: 202, headers: { "content-type": "application/json" } },
      ),
    ),
  );
  vi.stubGlobal("fetch", fetchMock);
  const intent = {
    idempotencyKey: "one-intent",
    reasonCodes: ["platform_failure"],
    maxReplacements: 256,
  } as const;

  await retryRunGroupFailures(GROUP_ID, { ...intent, action: "regrade" });
  await retryRunGroupFailures(GROUP_ID, intent);

  const bodies = fetchMock.mock.calls.map(
    (call) => JSON.parse(String((call as unknown as [string, RequestInit])[1].body)),
  );
  expect(bodies[0]).toMatchObject({ action: "regrade", max_replacements: 256 });
  expect(bodies[1]).not.toHaveProperty("action");
});

it("names each asked group after the page when it reads only some", async () => {
  const fetchMock = vi.fn<typeof fetch>(async () => Response.json({ items: [], total: 0, limit: 50, offset: 0 }));
  vi.stubGlobal("fetch", fetchMock);

  await fetchRunGroups(datasetSource(DATASET_ID), { limit: 50, groupIds: [GROUP_ID, JOB_ID] });

  expect(String(fetchMock.mock.calls[0]?.[0])).toContain(
    `/run-groups?dataset_id=${DATASET_ID}&limit=50&offset=0&group_id=${GROUP_ID}&group_id=${JOB_ID}`,
  );
});

it("names a custom benchmark as the only task source", async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const source = customBenchmarkSource(benchmarkId);
  const fetchMock = vi
    .fn()
    .mockResolvedValue(
      new Response(JSON.stringify({ items: [], total: 0, limit: 50, offset: 0 }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
  vi.stubGlobal("fetch", fetchMock);

  await fetchRunGroups(source);
  await submitRunGroup({
    source,
    selection: { mode: "all" },
    idempotencyKey: "custom-intent",
    run: { agents: ["codex"], nAttempts: 1, sandbox: "docker" },
  }).catch(() => undefined);

  expect(String(fetchMock.mock.calls[0]?.[0])).toContain(
    `/run-groups?custom_benchmark_id=${benchmarkId}&limit=50&offset=0`,
  );
  const body = JSON.parse((fetchMock.mock.calls[1]?.[1] as RequestInit).body as string);
  expect(body.custom_benchmark_id).toBe(benchmarkId);
  expect(body).not.toHaveProperty("dataset_id");
  expect(sourceHref(source)).toBe(`/benchmarks/custom/${benchmarkId}`);
  expect(sourceHref(datasetSource(DATASET_ID))).toBe(`/benchmarks/${DATASET_ID}`);
});

it("keeps a source id inside its own part of the benchmark link", () => {
  expect(sourceHref(datasetSource("../a?b#c"))).toBe("/benchmarks/..%2Fa%3Fb%23c");
  expect(sourceHref(customBenchmarkSource("../a?b#c"))).toBe("/benchmarks/custom/..%2Fa%3Fb%23c");
});

it("offers a group for analysis unless every slot was cancelled and no attempt ever ran", () => {
  /** `RunGroupProgress` as `RunGroupRead.progress` maps it: per-task child statuses, current executions only. */
  const progress = (succeeded: number, cancelled: number): RunGroupProgress => ({
    queuedCount: 0, runningCount: 0, placingCount: 0, acquiringCapacityCount: 0, bootingCount: 0, gradingCount: 0,
    agentPlacingCount: 0, agentAcquiringCapacityCount: 0, agentBootingCount: 0, agentRunningCount: 0,
    graderPlacingCount: 0, graderAcquiringCapacityCount: 0, graderBootingCount: 0, graderRunningCount: 0,
    terminalCount: succeeded + cancelled, succeededCount: succeeded, failedCount: 0, cancelledCount: cancelled,
  });
  /** `RunGroupRead.attempts`: outcomes of the group's retained trials. */
  const attempts = (complete: number): RunGroup["attempts"] => ({ completeCount: complete, scoredCount: complete, voidCount: 0, unscoredCount: 0, failedCount: 0, noAnswerCount: 0, refusalCount: 0, totalCount: 4 });
  /** A child as the API writes it: `currentJobId` is null when a task has several current executions. */
  const child = (jobId: string, currentJobId: string | null): RunGroupChild => ({ taskId: "t", jobId, currentJobId, status: "cancelled" });
  const group = (p: RunGroupProgress, a: RunGroup["attempts"], children: RunGroupChild[]) => ({ progress: p, attempts: a, children, trialDataVisible: true });
  expect(hasAnalyzableSlots(group(progress(0, 2), attempts(0), [child("a", "a"), child("b", "b")]))).toBe(false);
  // Several targets per task, all cancelled before they ran: the null current job is not a retry.
  expect(hasAnalyzableSlots(group(progress(0, 2), attempts(0), [child("a", null), child("b", null)]))).toBe(false);
  // Several targets per task, one finished: the task reads cancelled, but a retained trial completed.
  expect(hasAnalyzableSlots(group(progress(0, 2), attempts(2), [child("a", null), child("b", null)]))).toBe(true);
  // A failed slot was retried and the replacement cancelled: the earlier attempt is still in the lineage.
  expect(hasAnalyzableSlots(group(progress(0, 2), attempts(0), [child("a", "a2"), child("b", "b")]))).toBe(true);
  expect(hasAnalyzableSlots(group(progress(1, 1), attempts(1), [child("a", "a")]))).toBe(true);
});

/** A stored row's summary as `_parts` writes it: the list item less `children` and
 *  `harbor_aggregates`, the two collapsed facts, and a stockout of marks and their life. */
function storedSummary(stockout: unknown = null) {
  const summary: Record<string, unknown> = { ...groupWire({ stockout: null }) };
  delete summary.children;
  delete summary.harbor_aggregates;
  return { ...summary, trial_data_visible: true, stockout, has_nonterminal_child: true, has_analyzable_slots: false };
}

it("reads a stored row as the list item REST returns, with its collapsed facts and no children", () => {
  const listed = fromWire(groupWireSchema.parse(groupWire({ stockout: null })));
  const stored = fromStoredSummary(storedSummary(), Date.parse("2026-11-06T15:00:00Z"));

  expect(stored).toEqual({ ...listed, children: [], harborAggregates: [], summaryFacts: { hasNonterminalChild: true, hasAnalyzableSlots: false } });
  expect(hasAnalyzableSlots(stored!)).toBe(false);
});

it("ages a stored stockout's marks on the reader's clock as the API's stockout_read does", () => {
  const stockout = { machine_type: "n2-standard-4", region: "us-central1", ttl_seconds: 600,
    marks: [{ zone: "us-central1-b", observed_at: "2026-11-06T15:00:00Z" }, { zone: "us-central1-a", observed_at: "2026-11-06T15:05:00Z" }] };
  const at = (iso: string) => fromStoredSummary(storedSummary(stockout), Date.parse(iso))?.stockout;

  expect(at("2026-11-06T15:06:00Z")).toEqual({ machineType: "n2-standard-4", region: "us-central1",
    zones: ["us-central1-a", "us-central1-b"], lastSeenAt: "2026-11-06T15:05:00Z", expiresInSeconds: 240 });
  expect(at("2026-11-06T15:11:00Z")?.zones).toEqual(["us-central1-a"]);
  expect(at("2026-11-06T15:16:00Z")).toBeNull();
});

it("gives REST the read when a stored row will not parse", () => {
  expect(fromStoredSummary({ ...storedSummary(), progress: "broken" }, 0)).toBeNull();
  expect(fromStoredSummary({ group_id: GROUP_ID }, 0)).toBeNull();
});

/** Pre-v7 Zero summaries carry skill_overlay; the client strips it fail-closed until detail loads. */
it("fails closed on legacy skill_overlay inside a Zero stored summary", () => {
  const stored = fromStoredSummary({
    ...storedSummary(),
    skill_overlay: {
      overlay_id: "00000000-0000-4000-8000-000000000099",
      label: "secret prompt",
      folders: ["review"],
      manifest_digest: "sha256:" + "a".repeat(64),
    },
  }, 0);

  expect(stored?.skillOverlay).toBeNull();
});

/** A stored summary without trial_data_visible reads as withheld: no counts, cost or errors. */
it("fails closed on stored trial values without the shared privacy marker", () => {
  const summary: Record<string, unknown> = {
    ...storedSummary(),
    attempts: {
      complete_count: 1,
      scored_count: 1,
      void_count: 0,
      unscored_count: 0,
      failed_count: 0,
      no_answer_count: 0,
      refusal_count: 0,
      total_count: 1,
    },
    cost_usd: 1.25,
    root_error: "private failure",
    root_error_trial_id: TASK_ID,
    newer_version_task_ids: [TASK_ID],
  };
  delete summary.trial_data_visible;

  const stored = fromStoredSummary(summary, 0);

  expect(stored?.trialDataVisible).toBe(false);
  expect(stored?.attempts).toEqual({
    completeCount: null,
    scoredCount: null,
    voidCount: null,
    unscoredCount: null,
    failedCount: null,
    noAnswerCount: null,
    refusalCount: null,
    totalCount: 1,
  });
  expect(stored?.costUsd).toBeNull();
  expect(stored?.rootError).toBeNull();
  expect(stored?.rootErrorTrialId).toBeNull();
  expect(stored?.summaryFacts?.hasAnalyzableSlots).toBe(false);
  expect(storedNewerVersions(summary)).toEqual([]);
});

/** A Zero row with trial_data_visible false loses its counts, cost and newer-version task ids. */
it("withholds trial values from an explicitly unsafe Zero row", () => {
  const stored = fromStoredSummary({
    ...storedSummary(),
    trial_data_visible: false,
    has_nonterminal_child: true,
    attempts: {
      complete_count: 1,
      scored_count: 1,
      void_count: 0,
      unscored_count: 0,
      total_count: 1,
    },
    cost_usd: 1.25,
    newer_version_task_ids: [TASK_ID],
  }, 0);

  expect(stored?.trialDataVisible).toBe(false);
  expect(stored?.attempts.scoredCount).toBeNull();
  expect(stored?.costUsd).toBeNull();
  expect(stored?.summaryFacts?.hasNonterminalChild).toBe(false);
  expect(storedNewerVersions({
    trial_data_visible: false,
    newer_version_task_ids: [TASK_ID],
  })).toEqual([]);
});

/** A withheld group carries neither the stockout nor the quota pacing badge. */
it("withholds the stockout and quota pacing badges with trial data", () => {
  const stockout = { machine_type: "n2-standard-4", region: "us-central1", ttl_seconds: 600,
    marks: [{ zone: "us-central1-a", observed_at: "2026-11-06T15:05:00Z" }] };
  const quota_paced = { metric: "CPUS", headroom: 8, limit: 24, wave_size: 2, group_size: 4,
    quota_console_url: null };
  const now = Date.parse("2026-11-06T15:06:00Z");
  /** The same stored group with its trial data shown or withheld. */
  const row = (visible: boolean) =>
    fromStoredSummary({ ...storedSummary(stockout), quota_paced, trial_data_visible: visible }, now);

  expect(row(true)?.stockout).toMatchObject({ machineType: "n2-standard-4", region: "us-central1" });
  expect(row(true)?.quotaPaced).toMatchObject({ metric: "CPUS", headroom: 8, limit: 24, waveSize: 2, groupSize: 4 });
  expect(row(false)?.stockout).toBeNull();
  expect(row(false)?.quotaPaced).toBeNull();
});

/** fromWire drops a withheld group's child status, stage, phase and progress counts. */
it("withholds child status, progress and elapsed time with trial data", () => {
  const group = fromWire(groupWireSchema.parse(groupWire({
    trial_data_visible: false,
    children: [{
      task_id: TASK_ID,
      job_id: JOB_ID,
      current_job_id: JOB_ID,
      status: "running",
      stage: "running",
      phase: "agent",
    }],
    progress: {
      queued_count: 2,
      running_count: 1,
      terminal_count: 1,
      succeeded_count: 1,
      failed_count: 0,
      cancelled_count: 0,
    },
    elapsed_seconds: 3600,
  })));

  expect(group.children[0]).toMatchObject({ status: null, stage: null, phase: null });
  expect(Object.values(group.progress).every((count) => count === null)).toBe(true);
  expect(group.elapsedSeconds).toBeNull();
});

/** A withheld REST group is never offered for Analyze, whatever its counts say. */
it("does not offer Analyze from a withheld REST group", () => {
  const group = fromWire(groupWireSchema.parse(groupWire({
    trial_data_visible: false,
    children: [{
      task_id: TASK_ID,
      job_id: JOB_ID,
      current_job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      status: "succeeded",
    }],
    attempts: {
      complete_count: 1,
      scored_count: 1,
      void_count: 0,
      unscored_count: 0,
      total_count: 1,
    },
  })));

  expect(hasAnalyzableSlots(group)).toBe(false);
});

/** A withheld stored row whose analyzable facts are stale still offers no Analyze. */
it("does not offer Analyze when a withheld stored row carries stale facts", () => {
  const group = fromWire(groupWireSchema.parse(groupWire({
    trial_data_visible: false,
    children: [],
    progress: {
      queued_count: 0,
      running_count: 0,
      terminal_count: 0,
      succeeded_count: 0,
      failed_count: 0,
      cancelled_count: 0,
    },
  })));

  expect(hasAnalyzableSlots({
    ...group,
    summaryFacts: { hasNonterminalChild: true, hasAnalyzableSlots: true },
  })).toBe(false);
});

it("reads the failed execution's trial id only as the UUID the API declares", () => {
  /** Parse one failed group whose `root_error_trial_id` is *id*. */
  const read = (id: unknown) =>
    groupWireSchema.safeParse(groupWire({ root_error: "buildx failed", root_error_trial_id: id }));

  expect(read(TASK_ID).data?.root_error_trial_id).toBe(TASK_ID);
  expect(read(null).data?.root_error_trial_id).toBeNull();
  expect(read("../files/archive").success).toBe(false);
});

/** A REST group without trial_data_visible reads as withheld, hiding its errors and outcomes. */
it("fails closed on a markerless REST group response", () => {
  const wire: Record<string, unknown> = groupWire({
    root_error: "private failure",
    root_error_trial_id: TASK_ID,
    root_error_task_id: TASK_ID,
    children: [
      {
        task_id: TASK_ID,
        task_name: "acme/private-task",
        job_id: JOB_ID,
        current_job_id: JOB_ID,
        status: "failed",
        error: "private child error",
        failure_stage: "grader",
        failure_reason: "verifier_not_scored",
        failure_trial_id: TASK_ID,
        outcomes: { scored: 1, void: 0, unscored: 0, failed: 0 },
        void_trials: [
          {
            trial_id: TASK_ID,
            exception_type: "private trial",
            outcome: "void",
          },
        ],
      },
    ],
  });
  delete wire.trial_data_visible;

  const group = fromWire(groupWireSchema.parse(wire));

  expect(group.trialDataVisible).toBe(false);
  expect(group.rootError).toBeNull();
  expect(group.rootErrorTrialId).toBeNull();
  expect(group.rootErrorTaskId).toBeNull();
  expect(group.children[0]).toMatchObject({
    error: null,
    failureStage: null,
    failureReason: null,
    failureTrialId: null,
    outcomes: null,
    voidTrials: [],
  });
});

/** The API's withheld group, with every attempt and progress count null, parses and maps to nulls. */
it("accepts the null attempt and progress counts of a withheld API group", () => {
  /** Each named count set to null, as the API sends a withheld group. */
  const nullCounts = (names: readonly string[]) =>
    Object.fromEntries(names.map((name) => [name, null]));
  const wire = groupWire({
    trial_data_visible: false,
    attempts: {
      ...nullCounts([
        "complete_count", "scored_count", "void_count", "unscored_count",
        "failed_count", "no_answer_count", "refusal_count",
      ]),
      total_count: 1,
    },
    progress: nullCounts([
      "queued_count", "running_count", "placing_count", "acquiring_capacity_count",
      "booting_count", "grading_count", "agent_placing_count",
      "agent_acquiring_capacity_count", "agent_booting_count", "agent_running_count",
      "grader_placing_count", "grader_acquiring_capacity_count", "grader_booting_count",
      "grader_running_count", "terminal_count", "succeeded_count", "failed_count",
      "cancelled_count",
    ]),
  });

  const group = fromWire(groupWireSchema.parse(wire));

  expect(group.attempts).toEqual({
    completeCount: null,
    scoredCount: null,
    voidCount: null,
    unscoredCount: null,
    failedCount: null,
    noAnswerCount: null,
    refusalCount: null,
    totalCount: 1,
  });
  expect(Object.values(group.progress).every((count) => count === null)).toBe(true);
});
