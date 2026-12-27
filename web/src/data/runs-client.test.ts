import { afterEach, describe, expect, it, vi } from "vitest";

import { RUN_WINDOW } from "../../../services/zero/src/queries";
import {
  MAX_RUN_PAGE,
  RUN_PAGE_SIZE,
  RunRequestError,
  fetchActiveRuns,
  fetchTaskRunBatch,
  fetchRuns,
  fetchRunTrialSummaries,
  FINISHED_RUN_STATUSES,
  deleteOwnerRuns,
  previewOwnerRunDeletion,
  runActiveRefusal,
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
  it.each([null, 2])("uses the recorded execution version %s for an import", async (version) => {
    const imported = { trial_id: TRIAL_ID, source_trial_id: null, label: null, version,
      executed: null, grader: null, earned: 1, available: 2, models: [], usage_usd: null,
      unpriced: null, comparison: null };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire({ task_version: 3, imported })])));
    expect((await fetchRuns({ status: "succeeded" }))?.items[0]?.taskVersion).toBe(version);
  });

  /** A matched failure trial id survives the wire-to-camel mapping. */
  it("maps a matched failure trial id", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      page([runWire({ failure_trial_id: TRIAL_ID })]),
    );
    vi.stubGlobal("fetch", fetchMock);

    const result = await fetchRuns({ status: "failed" });

    expect(result?.items[0]?.failureTrialId).toBe(TRIAL_ID);
  });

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
      hasDimensionScores: false,
      solved: true,
      humanPreference: null,
      costUsd: 0.36,
      retainedMetrics: null,
      inputTokens: null, cachedTokens: null, outputTokens: null,
      lastError: null,
      failureStage: null,
      failureReason: null,
      failureTrialId: undefined,
      failureRetryable: null,
      canRetryAgent: undefined,
      continuation: undefined,
      modelLoadSettings: undefined,
      modelParallelSlots: undefined,
      modelQuantization: undefined,
      modelReasoning: undefined,
      modelSampling: undefined,
      skillOverlay: undefined,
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

  /** Verifies failure_trial_id preserves UUID, explicit null, and omitted states. */
  it("maps failure_trial_id on REST and Zero stored rows (STA-67)", async () => {
    const failedTrialId = "44444444-4444-4444-8444-444444444444";
    const wire = runWire({
      status: "failed",
      last_error: "RewardFileNotFoundError: missing reward.txt",
      failure_stage: "grader",
      failure_reason: "verifier_not_scored",
      failure_retryable: false,
      failure_trial_id: failedTrialId,
      trial_ids: [TRIAL_ID, failedTrialId],
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([wire])));
    const result = await fetchRuns();
    expect(result?.items[0]?.failureTrialId).toBe(failedTrialId);

    const zeroRun = runFromZeroRow({
      jobId: JOB_ID,
      submittedAt: Date.parse("2026-08-27T02:15:00Z"),
      statusRank: 3,
      hasReward: false,
      bestReward: null,
      graded: true,
      row: wire,
    });
    expect(zeroRun.failureTrialId).toBe(failedTrialId);

    const nullZero = runFromZeroRow({
      jobId: JOB_ID,
      submittedAt: Date.parse("2026-08-27T02:15:00Z"),
      statusRank: 3,
      hasReward: false,
      bestReward: null,
      graded: true,
      row: runWire({ failure_trial_id: null }),
    });
    expect(nullZero.failureTrialId).toBeNull();

    const omittedZero = runFromZeroRow({
      jobId: JOB_ID,
      submittedAt: Date.parse("2026-08-27T02:15:00Z"),
      statusRank: 3,
      hasReward: false,
      bestReward: null,
      graded: true,
      row: runWire(),
    });
    expect(omittedZero.failureTrialId).toBeUndefined();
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

  it("shows a validation refusal's messages, as the Delete run menu did before the move", /** A 422 keeps every validation message in the thrown error. */ async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      detail: [{ msg: "job_ids must not be empty" }, { msg: "job_ids[0] is not a UUID" }],
    }, 422)));

    await expect(previewOwnerRunDeletion(["not-a-uuid"])).rejects.toMatchObject({
      name: "RunRequestError",
      status: 422,
      message: "job_ids must not be empty; job_ids[0] is not a UUID",
    });
  });

  it("previews the selected runs, then deletes them by the returned token", /** Both calls hit their route with the body the API expects. */ async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(json({ preview_token: "tok", job_ids: [JOB_ID], expires_at: "2099-01-01T00:00:00Z" }))
      .mockResolvedValueOnce(json({ purge_id: TRIAL_ID, deleted_job_ids: [JOB_ID], failed_job_ids: [] }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(previewOwnerRunDeletion([JOB_ID])).resolves.toEqual({
      preview_token: "tok", job_ids: [JOB_ID], expires_at: "2099-01-01T00:00:00Z",
    });
    await expect(deleteOwnerRuns("tok")).resolves.toEqual({
      purge_id: TRIAL_ID, deleted_job_ids: [JOB_ID], failed_job_ids: [],
    });
    const [preview, remove] = fetchMock.mock.calls;
    expect(new URL(preview[0], "http://x").pathname).toMatch(/\/runs\/delete\/preview$/);
    expect(preview[1]).toMatchObject({ method: "POST" });
    expect(JSON.parse(preview[1].body)).toEqual({ job_ids: [JOB_ID] });
    expect(new URL(remove[0], "http://x").pathname).toMatch(/\/runs\/delete$/);
    expect(remove[1]).toMatchObject({ method: "POST" });
    expect(JSON.parse(remove[1].body)).toEqual({ preview_token: "tok" });
  });

  it("refuses a deletion answer missing its per-run outcome", /** An answer without `failed_job_ids` fails to parse. */ async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ purge_id: TRIAL_ID, deleted_job_ids: [JOB_ID] })));

    await expect(deleteOwnerRuns("tok")).rejects.toThrow();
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
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([], { next_cursor: null })));

    await fetchActiveRuns({
      dataset: "apex-agents",
      grouped: false,
    });

    expect(lastRequestUrl()).toContain("/runs/active?dataset=apex-agents");
    expect(lastRequestUrl()).toContain("grouped=false");
  });

  /** Zero lists every run in flight, so REST's answer must too: the strip has no next page. */
  it("reads every page of the runs in flight at the server's largest page, so none is left off", async () => {
    const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    const wires = Array.from({ length: 250 }, (_, n) => runWire({ job_id: id(n) }));
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(page(wires.slice(0, 200), { total: 250, limit: 200, next_cursor: id(199) }))
      .mockResolvedValueOnce(page(wires.slice(200), { total: 250, limit: 200, offset: 200, next_cursor: null })));

    const answer = await fetchActiveRuns({});

    const urls = vi.mocked(fetch).mock.calls.map((call) => new URLSearchParams(String(call[0]).split("?")[1]));
    expect(urls.map((params) => [params.get("limit"), params.get("cursor")])).toEqual([["200", null], ["200", id(199)]]);
    expect(answer?.items).toHaveLength(250);
    expect(answer?.total).toBe(250);
  });

  it("steps by the page the server gave when it clamps the size asked, so no run in flight is skipped", async () => {
    const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    const wires = Array.from({ length: 250 }, (_, n) => runWire({ job_id: id(n) }));
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(page(wires.slice(0, 100), { total: 250, limit: 100, next_cursor: id(99) }))
      .mockResolvedValueOnce(page(wires.slice(100, 200), { total: 250, limit: 100, offset: 100, next_cursor: id(199) }))
      .mockResolvedValueOnce(page(wires.slice(200), { total: 250, limit: 100, offset: 200, next_cursor: null })));

    const answer = await fetchActiveRuns({});

    const cursors = vi.mocked(fetch).mock.calls.map((call) => new URLSearchParams(String(call[0]).split("?")[1]).get("cursor"));
    expect(cursors).toEqual([null, id(99), id(199)]);
    expect(answer?.items).toHaveLength(250);
  });

  it("counts a run once when a run starting between reads shifts it onto the next page too", async () => {
    const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    const wires = Array.from({ length: 250 }, (_, n) => runWire({ job_id: id(n) }));
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(page(wires.slice(0, 200), { total: 250, limit: 200, next_cursor: id(199) }))
      .mockResolvedValueOnce(page(wires.slice(199), { total: 250, limit: 200, offset: 200, next_cursor: null })));

    const answer = await fetchActiveRuns({});

    expect(answer?.items.map((run) => run.jobId).filter((jobId) => jobId === id(199))).toHaveLength(1);
    expect(answer?.items).toHaveLength(250);
    expect(answer?.total).toBe(250);
  });

  it("keeps every run still in flight when the first one finishes between two pages", async () => {
    const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    // Newest first, the order the server lists runs in flight; a cursor names a position in that order.
    const newestFirst = Array.from({ length: 250 }, (_, n) => id(249 - n));
    const finished = new Set<string>();
    let reads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const params = new URLSearchParams(String(input).split("?")[1]);
      const limit = Math.min(Number(params.get("limit")), 200);
      const offset = Number(params.get("offset") ?? 0);
      const cursor = params.get("cursor");
      const inFlight = newestFirst.filter((jobId) => !finished.has(jobId));
      const rows = cursor
        ? newestFirst.slice(newestFirst.indexOf(cursor) + 1).filter((jobId) => !finished.has(jobId))
        : inFlight.slice(offset);
      const shown = rows.slice(0, limit);
      reads += 1;
      // The newest run finishes after the first page is read, before the next read.
      if (reads === 1) finished.add(newestFirst[0] as string);
      const nextCursor = shown.length === limit ? shown[shown.length - 1] : null;
      return json({ items: shown.map((jobId) => runWire({ job_id: jobId })), total: inFlight.length, limit, offset, next_cursor: nextCursor });
    }));

    const answer = await fetchActiveRuns({});

    const returned = new Set(answer?.items.map((run) => run.jobId));
    const stillInFlight = newestFirst.slice(1);
    expect(stillInFlight.filter((jobId) => !returned.has(jobId))).toEqual([]);
  });

  it("forwards a custom benchmark scope", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([], { next_cursor: null })));

    await fetchActiveRuns({ customBenchmark: "5d0c1e2f-0000-4000-8000-00000000c0de" });

    expect(lastRequestUrl()).toContain(
      "/runs/active?custom_benchmark=5d0c1e2f-0000-4000-8000-00000000c0de",
    );
  });

  it.each([
    ["with a limit", { limit: 2 }],
    ["without one", {}],
  ])("sends the caller's cursor and reads only the page it starts, %s", async (_label, scope) => {
    const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(page([runWire({ job_id: id(5) })], { next_cursor: id(5) }))
      .mockResolvedValueOnce(page([runWire({ job_id: id(4) })], { next_cursor: null })));

    const answer = await fetchActiveRuns({ ...scope, cursor: id(9) });

    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1);
    expect(new URLSearchParams(lastRequestUrl().split("?")[1]).get("cursor")).toBe(id(9));
    expect(answer?.items.map((run) => run.jobId)).toEqual([id(5)]);
  });

  it.each([
    ["with a limit", { limit: 2 }],
    ["without one", {}],
  ])("refuses an active-run page that names no cursor, so a walk cannot end early on an older API, %s", async (_label, scope) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire()], { total: 2 })));

    await expect(fetchActiveRuns(scope)).rejects.toThrow("sent no next_cursor");
  });

  it("keeps walking after a short page that still names a cursor", async () => {
    const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(page([runWire({ job_id: id(1) }), runWire({ job_id: id(2) })], { next_cursor: id(2) }))
      .mockResolvedValueOnce(page([runWire({ job_id: id(3) })], { offset: 2, next_cursor: null })));

    const answer = await fetchActiveRuns({});

    const cursors = vi.mocked(fetch).mock.calls.map((call) => new URLSearchParams(String(call[0]).split("?")[1]).get("cursor"));
    expect(cursors).toEqual([null, id(2)]);
    expect(answer?.items.map((run) => run.jobId)).toEqual([id(1), id(2), id(3)]);
  });
});

describe("fetchRuns", () => {
  it("does not send a cursor, which GET /runs does not read", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([])));

    await fetchRuns({ cursor: "00000000-0000-4000-8000-000000000009" });

    expect(new URLSearchParams(lastRequestUrl().split("?")[1]).has("cursor")).toBe(false);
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
    expect(displayRunModels("self-hosted/org/a + openai/b")).toBe("a + b");
    expect(displayRunModels("openai/b")).toBe("b");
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
    ["a cursor", { cursor: "00000000-0000-4000-8000-000000000009" }],
  ])("leaves %s to REST", (_name, query) => {
    expect(runActiveZeroArgs(query)).toBeUndefined();
  });
});

describe("runActiveRefusal", () => {
  it("refuses a cursor while a replica is mounted, as it refuses an offset", () => {
    expect(runActiveRefusal({ cursor: "00000000-0000-4000-8000-000000000009" }, true)).toBeInstanceOf(Error);
    expect(runActiveRefusal({ offset: 10 }, true)).toBeInstanceOf(Error);
  });

  it("reads a cursor from REST when no replica is mounted", () => {
    expect(runActiveRefusal({ cursor: "00000000-0000-4000-8000-000000000009" }, false)).toBeUndefined();
  });
});

describe("runFromZeroRow", () => {
  /** A stored run row holding the public run json REST would serve. */
  const stored = (overrides: Record<string, unknown> = {}) => ({ jobId: JOB_ID, row: runWire(overrides), submittedAt: Date.parse("2026-08-27T02:15:00Z"), statusRank: 4, hasReward: true, bestReward: 1, graded: true });

  it("reads the stored row as the run REST returns for the same wire row", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire()])));
    const rest = (await fetchRuns())!.items[0];
    expect(runFromZeroRow(stored())).toEqual(rest);
  });

  it("reads visible dimension scores from REST and Zero without manufacturing an overall reward", async () => {
    const team = { agents: ["team-harness"], best_reward: null, solved: null, trial_rewards: { [TRIAL_ID]: null } };
    const scored = { ...team, has_dimension_scores: true };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(page([runWire(scored), runWire({ ...team, job_id: TASK_ID })])));
    const [current, legacy] = (await fetchRuns())!.items;
    const columns = { hasReward: false, bestReward: null, graded: false };
    const expected = { reward: null, solved: null, hasDimensionScores: true };
    expect(current).toMatchObject(expected);
    expect(runFromZeroRow({ ...stored(scored), ...columns })).toMatchObject(expected);
    expect(legacy?.hasDimensionScores).toBe(false);
    expect(runFromZeroRow({ ...stored(team), ...columns }).hasDimensionScores).toBe(false);
  });

  it("leaves retry permission unknown, since a stored row never holds the viewer's", () => {
    expect(runFromZeroRow(stored({ can_retry_agent: false }))).toHaveProperty("canRetryAgent", undefined);
  });

  /** An explicit null part clears the row's preference instead of leaving it unchanged. */
  it("distinguishes an explicit null preference part from no part", () => {
    const preference = { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1, leading: true };
    const row = stored({ human_preference: preference });
    expect(runFromZeroRow(row).humanPreference).toMatchObject({ preferred: 1, leading: true });
    expect(runFromZeroRow({ ...row, preferenceParts: [{ preference: { human_preference: null } }] }).humanPreference).toBeNull();
  });

  it("refuses a row that is not a run", () => {
    expect(() => runFromZeroRow({ ...stored(), row: { job_id: "no" } })).toThrow();
  });
});
