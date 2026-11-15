import { afterEach, describe, expect, it, vi } from "vitest";

import { RUN_WINDOW } from "../../../services/zero/src/queries";
import {
  MAX_RUN_PAGE,
  RUN_PAGE_SIZE,
  RunRequestError,
  fetchActiveRuns,
  fetchViewerReads,
  fetchRunCount,
  fetchTaskRunBatch,
  fetchRuns,
  fetchRunTrialSummaries,
  FINISHED_RUN_STATUSES,
  runActiveZeroArgs,
  runFromZeroRow,
  runListZeroArgs,
  runQueryString,
  type RunQuery,
} from "./runs-client";

const JOB_ID = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";
const BENCHMARK_ID = "5f0c4b7e-8a52-4c1d-9b3e-2d6f1a7c9e40";
const TRIAL_ID = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function runWire(overrides: Record<string, unknown> = {}) {
  return {
    /* The landed RunRead wire (reconciled at integration, 2026-08-27):
       task_org / dataset_id+dataset_name / agents[] / models[] /
       best_reward replaced the planning-contract names. */
    job_id: JOB_ID,
    task_id: TASK_ID,
    task_name: "world131-ib-05",
    task_org: "apex-agents",
    dataset_id: "3ca16ac3-0000-4000-8000-000000000001",
    dataset_name: "apex-agents/apex-agents",
    agents: ["codex"],
    models: ["gpt-5.4"],
    status: "succeeded",
    cancel_requested_at: null,
    best_reward: 1,
    solved: true,
    cost_usd: 0.36,
    last_error: null,
    submitted_at: "2026-08-27T02:15:00Z",
    started_at: "2026-08-27T02:15:04Z",
    finished_at: "2026-08-27T02:17:41Z",
    submitted_by: "dev-contributor",
    trial_ids: [TRIAL_ID],
    ...overrides,
  };
}

function page(items: unknown[], overrides: Record<string, unknown> = {}) {
  return json({ items, total: items.length, limit: 50, offset: 0, ...overrides });
}

function lastRequestUrl(): string {
  const mock = vi.mocked(fetch).mock;
  return String(mock.calls[mock.calls.length - 1]?.[0]);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("runQueryString", () => {
  it("sends a status list as one repeated status parameter per value", () => {
    const params = new URLSearchParams(runQueryString({ status: FINISHED_RUN_STATUSES }));
    expect(params.getAll("status")).toEqual(["succeeded", "failed", "cancelled"]);
  });

  it("requests complete grades only when explicitly enabled", () => {
    expect(new URLSearchParams(runQueryString({ gradedOnly: true })).get("graded_only")).toBe("true");
    expect(new URLSearchParams(runQueryString({ gradedOnly: false })).has("graded_only")).toBe(false);
  });

  it("names every filter, sort, and window the server owns", () => {
    const query = runQueryString({
      status: "failed",
      taskId: TASK_ID,
      dataset: "apex-agents/apex-agents",
      grouped: false,
      agent: "codex",
      since: "2026-08-26T00:00:00.000Z",
      submittedBy: "dev-contributor",
      q: "ledger",
      sort: "reward",
      order: "asc",
      limit: 25,
      offset: 50,
    });

    expect(Object.fromEntries(new URLSearchParams(query))).toEqual({
      status: "failed",
      task_id: TASK_ID,
      dataset: "apex-agents/apex-agents",
      grouped: "false",
      agent: "codex",
      since: "2026-08-26T00:00:00.000Z",
      submitted_by: "dev-contributor",
      q: "ledger",
      sort: "reward",
      order: "asc",
      limit: "25",
      offset: "50",
    });
  });

  it("omits absent filters rather than sending empty ones", () => {
    // An empty `status=` is a filter the server has to interpret; the absence
    // of the parameter is not.
    expect(Object.fromEntries(new URLSearchParams(runQueryString({})))).toEqual({
      limit: "50",
      offset: "0",
    });
  });

  it("clamps the window to the server's own page ceiling", () => {
    const params = new URLSearchParams(runQueryString({ limit: 5_000 }));
    expect(params.get("limit")).toBe(String(MAX_RUN_PAGE));
  });
});

describe("fetchRuns", () => {
  it("maps the wire row to camel case", async () => {
    const fetchMock = vi.fn().mockResolvedValue(page([runWire()]));
    vi.stubGlobal("fetch", fetchMock);

    const result = await fetchRuns({ status: "succeeded" });

    expect(lastRequestUrl()).toContain("/runs?status=succeeded");
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: "GET" });
    expect(result?.items[0]).toEqual({
      jobId: JOB_ID,
      taskId: TASK_ID,
      taskName: "world131-ib-05",
      taskVersion: null,
      org: "apex-agents",
      dataset: "apex-agents/apex-agents",
      agent: "codex",
      model: "gpt-5.4",
      status: "succeeded",
      stage: null,
      cancelRequestedAt: null,
      reward: 1,
      solved: true,
      humanPreference: null,
      costUsd: 0.36,
      retainedMetrics: null,
      inputTokens: null, cachedTokens: null, outputTokens: null,
      lastError: null,
      failureStage: null,
      failureReason: null,
      failureRetryable: null,
      retryOfJobId: null,
      retryOfTrialId: null,
      replacedByJobId: null,
      replacedByJobStatus: null,
      submittedAt: "2026-08-27T02:15:00Z",
      startedAt: "2026-08-27T02:15:04Z",
      finishedAt: "2026-08-27T02:17:41Z",
      submittedBy: "dev-contributor",
      trialIds: [TRIAL_ID],
      trialRewards: {},
      trialSummaries: {},
      trialSummariesDeferred: false,
      reasoningEfforts: [],
      evaluationConfigurations: [],
      evaluationConfigurationUnresolvedCount: 0,
      evaluationConfigurationUnrecorded: [],
    });
  });

  it("maps an execution-integrity run's saved preference counts and its lead", async () => {
    // RunRead.human_preference, as services/human_review_results.py `run_preferences` writes it.
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({
      human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1, leading: true },
    })])));
    const result = await fetchRuns();
    expect(result?.items[0]?.humanPreference).toEqual({ role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true });
  });

  it("maps each populated trial score including zero and unknown", async () => {
    const ids = [TRIAL_ID, "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003"];
    const rewards = { [ids[0]]: 0, [ids[1]]: 0.55, [ids[2]]: null };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({ trial_ids: ids, trial_rewards: rewards })])));
    const result = await fetchRuns();
    expect(result?.items[0]?.trialIds).toEqual(ids);
    expect(result?.items[0]?.trialRewards).toEqual(rewards);
  });

  it("maps strict evaluation configuration including reasoning effort", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({
      evaluation_configurations: [{
        digest: `sha256:${"a".repeat(64)}`,
        model_provider: "openai",
        model_name: "gpt-5.5",
        model_quantization: "fp8",
        harness: "codex",
        harness_version: "1.2.3",
        reasoning_effort: "xhigh",
        agent_options: { reasoning_effort: "xhigh" },
        judge: {
          backend: "codex",
          model: "gpt-5.2",
          effort: "high",
          model_quantization: "int8",
        },
      }],
    })])));

    const result = await fetchRuns();

    expect(result?.items[0]?.evaluationConfigurations).toEqual([
      expect.objectContaining({
        harnessVersion: "1.2.3",
        reasoningEffort: "xhigh",
        modelQuantization: "fp8",
        judge: expect.objectContaining({ modelQuantization: "int8" }),
      }),
    ]);
  });

  it("maps configured reasoning independently of strict comparability", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({
      reasoning_efforts: ["xhigh"],
      evaluation_configurations: [],
      evaluation_configuration_unresolved_count: 1,
    })])));

    const result = await fetchRuns();

    expect(result?.items[0]?.reasoningEfforts).toEqual(["xhigh"]);
    expect(result?.items[0]?.evaluationConfigurations).toEqual([]);
    expect(result?.items[0]?.evaluationConfigurationUnresolvedCount).toBe(1);
  });

  /** The runs client maps each run's per-reason counts. */
  it("maps why each unrecorded trial has no leaderboard record", async () => {
    // RunRead.evaluation_configuration_unrecorded, as `UnrecordedReasonCountRead.listed` writes it.
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({
      evaluation_configuration_unresolved_count: 1,
      evaluation_configuration_unrecorded: [
        { reason: "cli_version_missing", text: "The CLI or its version was not recorded.", count: 1 },
      ],
    })])));

    const result = await fetchRuns();

    expect(result?.items[0]?.evaluationConfigurationUnrecorded).toEqual([
      { reason: "cli_version_missing", text: "The CLI or its version was not recorded.", count: 1 },
    ]);
  });

  it("maps a self-hosted run's frozen quant, reasoning and sampling", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({
      models: ["openai/sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-bf0e9c66"],
      model_quantization: "UD-IQ1_M",
      model_reasoning: { supports: true, default_effort: null },
      model_sampling: { temperature: 0.6, top_p: 0.95 },
    })])));

    const result = await fetchRuns();

    expect(result?.items[0]?.modelQuantization).toBe("UD-IQ1_M");
    expect(result?.items[0]?.modelSampling).toEqual({ temperature: 0.6, top_p: 0.95 });
    expect(result?.items[0]?.modelReasoning).toEqual({
      supports: true,
      defaultEffort: null,
    });
  });

  it("maps a continuation record and leaves a single-turn run without one", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([
      runWire({ continuation: { applied: ["codex"], unsupported: ["aider"] } }),
      runWire({}),
    ])));

    const result = await fetchRuns();

    expect(result?.items[0]?.continuation).toEqual({
      applied: ["codex"],
      unsupported: ["aider"],
    });
    expect(result?.items[1]?.continuation).toBeUndefined();
  });

  it("accepts a job held on its image pre-flight stages (427 Codex)", async () => {
    // Red before: the wire enum refused these stages and the page failed to parse.
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        page([
          runWire({ status: "pending", stage: "checking_images", finished_at: null }),
          runWire({ status: "running", stage: "publishing", finished_at: null }),
        ]),
      ),
    );

    const result = await fetchRuns();

    expect(result?.items.map((run) => run.stage)).toEqual([
      "checking_images",
      "publishing",
    ]);
  });

  /**
   * An errored run is a row, not a gap (principal item 1). The wire carries
   * the worker's own text and this seam passes it through untouched — a
   * summarised error is a different error.
   */
  it("keeps an errored run as a row with its error text", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        page([
          runWire({
            status: "failed",
            best_reward: null,
            finished_at: null,
            trial_ids: [],
            last_error: "worker: image pull failed for ghcr.io/ge/verifier",
          }),
        ]),
      ),
    );

    const result = await fetchRuns();

    expect(result?.items[0]).toMatchObject({
      status: "failed",
      reward: null,
      lastError: "worker: image pull failed for ghcr.io/ge/verifier",
      trialIds: [],
    });
  });

  it("retains an accepted cancellation while the job remains active", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        page([
          runWire({
            status: "running",
            cancel_requested_at: "2026-08-27T02:16:00Z",
          }),
        ]),
      ),
    );

    const result = await fetchRuns();

    expect(result?.items[0]).toMatchObject({
      status: "running",
      cancelRequestedAt: "2026-08-27T02:16:00Z",
    });
  });

  /**
   * The row shape is being written against the API lane's contract while that
   * lane is still in flight, so every field the plan lists as optional has to
   * tolerate its absence rather than throwing the whole page away.
   */
  it("tolerates a row that omits the optional columns", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        page([
          {
            job_id: JOB_ID,
            status: "running",
            submitted_at: "2026-08-27T02:15:00Z",
          },
        ]),
      ),
    );

    const result = await fetchRuns();

    expect(result?.items[0]).toMatchObject({
      jobId: JOB_ID,
      status: "running",
      taskId: null,
      dataset: null,
      lastError: null,
      trialIds: [],
    });
  });

  /**
   * A *list* endpoint never 404s for an empty filter, so a 404 here means the
   * router is not deployed — which the page says out loud rather than
   * rendering an error the reader cannot act on.
   */
  it("reads a 404 as an undeployed route, not as an empty result", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json({ detail: "Not Found" }, 404)),
    );

    await expect(fetchRuns()).resolves.toBeUndefined();
  });

  it("throws on a real failure rather than disguising it as a missing route", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json({ detail: "forbidden" }, 403)),
    );

    await expect(fetchRuns()).rejects.toBeInstanceOf(
      RunRequestError,
    );
  });

  it("throws rather than silently dropping a row it cannot parse", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(page([runWire({ status: "exploded" })])),
    );

    await expect(fetchRuns()).rejects.toThrow();
  });
});

describe("fetchTaskRunBatch", () => {
  it("loads and maps one graded page for every visible task in one request", async () => {
    const secondTaskId = "238920ac-ccea-4887-b7f7-d8e53cd0d2f3";
    const fetchMock = vi.fn().mockResolvedValue(json({
      tasks: [
        { task_id: TASK_ID, items: [runWire()], has_more: true, limit: 20, offset: 0 },
        {
          task_id: secondTaskId,
          items: [runWire({ task_id: secondTaskId })],
          has_more: false,
          limit: 20,
          offset: 0,
        },
      ],
    }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await fetchTaskRunBatch([TASK_ID, secondTaskId], 20);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toContain("/runs/by-tasks");
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({
      method: "POST",
      body: JSON.stringify({ task_ids: [TASK_ID, secondTaskId], limit: 20, offset: 0 }),
    });
    expect(result?.get(TASK_ID)?.items[0]?.taskId).toBe(TASK_ID);
    expect(result?.get(TASK_ID)?.hasMore).toBe(true);
    expect(result?.get(secondTaskId)?.items[0]?.taskId).toBe(secondTaskId);
    expect(result?.get(secondTaskId)?.hasMore).toBe(false);
  });
});

describe("fetchActiveRuns", () => {
  it("reads its own route and carries the caller's scope", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([])));

    await fetchActiveRuns({
      dataset: "apex-agents",
      grouped: false,
    });

    expect(lastRequestUrl()).toContain("/runs/active?dataset=apex-agents");
    expect(lastRequestUrl()).toContain("grouped=false");
  });

  it("forwards a custom benchmark scope", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([])));

    await fetchActiveRuns({ customBenchmark: "5d0c1e2f-0000-4000-8000-00000000c0de" });

    expect(lastRequestUrl()).toContain(
      "/runs/active?custom_benchmark=5d0c1e2f-0000-4000-8000-00000000c0de",
    );
  });
});

describe("runQueryString", () => {
  it("asks for every version only beside a task", () => {
    const params = new URLSearchParams(runQueryString({ taskId: TASK_ID, allVersions: true }));
    expect(params.get("task_id")).toBe(TASK_ID);
    expect(params.get("all_versions")).toBe("true");
    expect(new URLSearchParams(runQueryString({ allVersions: true })).has("all_versions")).toBe(
      false,
    );
  });

  it("keeps the version each run ran", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({ task_version: 3 })])));

    const result = await fetchRuns({ taskId: TASK_ID, allVersions: true });

    expect(result?.items[0]?.taskVersion).toBe(3);
  });

  it("names a custom benchmark and leaves grouped unset", () => {
    const query = new URLSearchParams(
      runQueryString({ customBenchmark: "5d0c1e2f-0000-4000-8000-00000000c0de" }),
    );

    expect(query.get("custom_benchmark")).toBe("5d0c1e2f-0000-4000-8000-00000000c0de");
    expect(query.has("grouped")).toBe(false);
  });
});

describe("displayRunModels", () => {
  it("shortens each model of a joined list, so no member is dropped", async () => {
    const { displayRunModels } = await import("./runs-client");
    // wire.models is joined with " + " (runRow); a self-hosted member is self-hosted/<server model id>.
    expect(displayRunModels("self-hosted/org/a + openai/b")).toBe("a + openai/b");
    expect(displayRunModels("openai/b")).toBe("openai/b");
    expect(displayRunModels(null)).toBeNull();
  });
});


/** Inline history receives lightweight per-trial evidence without borrowing run aggregates. */
it("keeps trial summaries keyed by retained trial id", async () => {
  const id = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";
  const summary = { started_at: null, finished_at: null, agent: "codex", agent_version: "1.0", model: "openai/gpt-6.1", reasoning_efforts: ["high"], cost_usd: 0.25, retained_metrics: null, n_input_tokens: 100, n_cache_tokens: 30, n_output_tokens: 20 };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({ trial_ids: [id], trial_summaries: { [id]: summary } })])));
  const result = await fetchRuns();
  expect(result?.items[0].trialSummaries?.[id]).toEqual(summary);
});

/** Detail requests carry only the explicitly requested trial IDs. */
it("marks deferred details and fetches one explicit trial summary batch", async () => {
  const summary = { started_at: null, finished_at: null, agent: "codex", agent_version: null, model: null, reasoning_efforts: [], cost_usd: null, retained_metrics: null, n_input_tokens: null, n_cache_tokens: null, n_output_tokens: null };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(page([runWire({ trial_summaries_deferred: true })])).mockResolvedValueOnce(json({ [TRIAL_ID]: summary })));
  expect((await fetchRuns())?.items[0].trialSummariesDeferred).toBe(true);
  expect(await fetchRunTrialSummaries([TRIAL_ID])).toEqual({ [TRIAL_ID]: summary });
  expect(lastRequestUrl()).toContain("/runs/trial-summaries");
  expect(JSON.parse(vi.mocked(fetch).mock.calls.at(-1)![1]!.body as string)).toEqual({ trial_ids: [TRIAL_ID] });
});

it.each([false, true])("maps current agent retry permission %s", async (allowed) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({ can_retry_agent: allowed })])));
  const result = await fetchRuns();
  expect(result?.items[0]).toHaveProperty("canRetryAgent", allowed);
});

describe("fetchRunCount", () => {
  it("counts under a list's filters and nothing of its page or order", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ total: 480 })));
    const total = await fetchRunCount({ status: "failed", dataset: DATASET_ID, q: "gpt", sort: "reward", order: "asc", limit: 50, offset: 100 });
    expect(total).toBe(480);
    const url = new URL(lastRequestUrl(), "http://api.test");
    expect(url.pathname).toMatch(/\/runs\/count$/);
    expect(Object.fromEntries(url.searchParams)).toEqual({ status: "failed", dataset: DATASET_ID, q: "gpt" });
  });

  it.each([404, 405, 501])("answers undefined where the route is not deployed (%d)", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ detail: "nope" }, status)));
    expect(await fetchRunCount({})).toBeUndefined();
  });

  it("refuses a body that is no count", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ total: "many" })));
    await expect(fetchRunCount({})).rejects.toThrow();
  });
});

describe("fetchViewerReads", () => {
  const OTHER_ID = "7a1d3c52-0b6e-4f4a-8c2d-9e5b1f3a6d70";
  const THIRD_ID = "0c8e5f10-6a4b-4d29-9f31-2b7d8e1c4a65";
  const wirePreference = { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 2, decided_count: 5, leading: true };

  it("asks what the viewer reads beyond the stored rows, and reads both answers", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ can_retry_agent: [JOB_ID], human_preference: { [OTHER_ID]: wirePreference, [THIRD_ID]: null } })));
    expect(await fetchViewerReads([JOB_ID, OTHER_ID, THIRD_ID])).toEqual({
      retry: new Set([JOB_ID]),
      preferences: new Map([[OTHER_ID, { role: "execution_integrity", reviewEnabled: true, preferred: 2, decided: 5, leading: true }], [THIRD_ID, null]]),
    });
    const url = new URL(lastRequestUrl(), "http://api.test");
    expect(url.pathname).toMatch(/\/runs\/viewer-reads$/);
    expect(url.searchParams.getAll("job_id")).toEqual([JOB_ID, OTHER_ID, THIRD_ID]);
  });

  it("holds no preference for an id the answer leaves out", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ can_retry_agent: [], human_preference: {} })));
    expect(await fetchViewerReads([JOB_ID])).toEqual({ retry: new Set(), preferences: new Map() });
  });

  it("asks nothing for no runs", async () => {
    vi.stubGlobal("fetch", vi.fn());
    expect(await fetchViewerReads([])).toEqual({ retry: new Set(), preferences: new Map() });
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each([404, 405, 501])("answers undefined where the route is not deployed (%d)", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ detail: "nope" }, status)));
    expect(await fetchViewerReads([JOB_ID])).toBeUndefined();
  });

  it("refuses a body that is no answer", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ can_retry_agent: "all" })));
    await expect(fetchViewerReads([JOB_ID])).rejects.toThrow();
  });
});

describe("runListZeroArgs", () => {
  const cursor = { jobId: JOB_ID, submittedAt: 1, statusRank: 2, hasReward: true, bestReward: 0.5 };
  it.each<[string, RunQuery, unknown]>([
    ["nothing", {}, { scope: {} }],
    ["status", { status: "failed" }, { scope: {}, statuses: ["failed"] }],
    ["several statuses", { status: ["failed", "cancelled"] }, { scope: {}, statuses: ["failed", "cancelled"] }],
    ["an empty status list", { status: [] }, { scope: {} }],
    ["taskId", { taskId: TASK_ID }, { scope: { taskId: TASK_ID } }],
    ["allVersions without a task, which REST ignores", { allVersions: true }, { scope: {} }],
    ["dataset", { dataset: DATASET_ID }, { scope: { datasetId: DATASET_ID } }],
    ["customBenchmark", { customBenchmark: BENCHMARK_ID }, { scope: { customBenchmarkId: BENCHMARK_ID } }],
    ["grouped true", { grouped: true }, { scope: { grouped: true } }],
    ["grouped false", { grouped: false }, { scope: { grouped: false } }],
    ["gradedOnly", { gradedOnly: true }, { scope: {}, gradedOnly: true }],
    ["agent", { agent: "codex" }, { scope: {}, agent: "codex" }],
    ["since", { since: "2026-08-27T02:15:00Z" }, { scope: {}, since: Date.parse("2026-08-27T02:15:00Z") }],
    ["submittedBy", { submittedBy: "dev-contributor" }, { scope: {}, submittedBy: "dev-contributor" }],
    ["sort submitted_at", { sort: "submitted_at" }, { scope: {}, sort: "submittedAt" }],
    ["sort status", { sort: "status" }, { scope: {}, sort: "status" }],
    ["sort reward", { sort: "reward" }, { scope: {}, sort: "reward" }],
    ["order asc", { order: "asc" }, { scope: {}, order: "asc" }],
    ["order desc", { order: "desc" }, { scope: {}, order: "desc" }],
    ["the table's page size and a first page", { limit: RUN_PAGE_SIZE, offset: 0 }, { scope: {} }],
  ])("maps %s", (_name, query, expected) => {
    expect(runListZeroArgs(query)).toEqual(expected);
  });

  it.each<[string, RunQuery]>([
    ["allVersions with a task", { taskId: TASK_ID, allVersions: true }],
    ["a dataset with a custom benchmark", { dataset: DATASET_ID, customBenchmark: BENCHMARK_ID }],
    ["a task that is not an id", { taskId: "task-a" }],
    ["a dataset that is not an id", { dataset: "apex-agents/apex-agents" }],
    ["a custom benchmark that is not an id", { customBenchmark: "mine" }],
    ["a search", { q: "gpt" }],
    ["a page size the window does not hold", { limit: 10 }],
    ["an offset", { offset: 50 }],
    ["a since REST would refuse", { since: "yesterday" }],
  ])("leaves %s to REST", (_name, query) => {
    expect(runListZeroArgs(query)).toBeUndefined();
  });

  it("starts after the cursor row", () => {
    expect(runListZeroArgs({}, cursor)).toEqual({ scope: {}, start: cursor });
  });

  it("keeps its page one short of the window that tells the table a next page exists", () => {
    expect(RUN_PAGE_SIZE + 1).toBe(RUN_WINDOW);
  });
});

describe("runActiveZeroArgs", () => {
  it.each<[string, RunQuery, unknown]>([
    ["nothing", {}, { scope: {} }],
    ["taskId", { taskId: TASK_ID }, { scope: { taskId: TASK_ID } }],
    ["dataset", { dataset: DATASET_ID }, { scope: { datasetId: DATASET_ID } }],
    ["customBenchmark", { customBenchmark: BENCHMARK_ID }, { scope: { customBenchmarkId: BENCHMARK_ID } }],
    ["grouped false", { grouped: false }, { scope: { grouped: false } }],
    ["submittedBy", { submittedBy: "dev-contributor" }, { scope: {}, submittedBy: "dev-contributor" }],
    ["the fields /runs/active ignores", { status: "failed", agent: "codex", gradedOnly: true, since: "2026-08-27T02:15:00Z", sort: "reward", order: "asc" }, { scope: {} }],
  ])("maps %s", (_name, query, expected) => {
    expect(runActiveZeroArgs(query)).toEqual(expected);
  });

  it.each<[string, RunQuery]>([
    ["allVersions with a task", { taskId: TASK_ID, allVersions: true }],
    ["a dataset with a custom benchmark", { dataset: DATASET_ID, customBenchmark: BENCHMARK_ID }],
    ["a task that is not an id", { taskId: "task-a" }],
    ["a search", { q: "gpt" }],
    ["a page size", { limit: 10 }],
    ["an offset", { offset: 10 }],
  ])("leaves %s to REST", (_name, query) => {
    expect(runActiveZeroArgs(query)).toBeUndefined();
  });
});

describe("runFromZeroRow", () => {
  /** A stored run row holding the public run json REST would serve. */
  const stored = (overrides: Record<string, unknown> = {}) => ({ jobId: JOB_ID, row: runWire(overrides), submittedAt: Date.parse("2026-08-27T02:15:00Z"), statusRank: 4, hasReward: true, bestReward: 1 });

  it("reads the stored row as the run REST returns for the same wire row", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire()])));
    const rest = (await fetchRuns())!.items[0];
    expect(runFromZeroRow(stored())).toEqual(rest);
  });

  it("leaves retry permission unknown, since a stored row never holds the viewer's", () => {
    expect(runFromZeroRow(stored({ can_retry_agent: false }))).toHaveProperty("canRetryAgent", undefined);
  });

  it("refuses a row that is not a run", () => {
    expect(() => runFromZeroRow({ ...stored(), row: { job_id: "no" } })).toThrow();
  });
});
