import { afterEach, expect, it, vi } from "vitest";
import { fetchTrialSetObservability, loadRunTraces, ObservabilitySizeError } from "./run-observability";
import { metricsReportSchema } from "./observability";

/** Restore fetch and clock state so each trace-loading case starts independently. */
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

/** Indexed rows remain authoritative while compact trace data arrives. */
function report(count = 1) {
  return metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "indexed", executions: Array.from({ length: count }, (_, i) => ({
    execution_id: `trial-${i}`, trial_id: `trial-${i}`, task_id: "task", task_name: "org/task", capability: null, harness: "codex", model: "model",
    outcome: "scored", reward: .5, trace_status: "unavailable", tools: {}, findings: {}, metrics: { cost_usd: { value: .5, covered: 1, eligible: 1, source: "indexed" } },
  })) });
}
const projection = { trace_status: "available", trace_steps: [{ turn: 1, input_tokens: 100, output_tokens: 0, cached_tokens: null, cost_usd: null }],
  metrics: { trace_cost_usd: { value: .4, covered: 1, eligible: 1, source: "primary ATIF final_metrics.total_cost_usd" } }, tools: { exec: 4 }, inner_tools: { exec_command: 3, apply_patch: 1, exec: 1 }, commands: { cat: 1, git: 1, rg: 1 } };

/** Trace enrichment must preserve indexed spend and consume only compact responses. */
it("requests compact metrics only and preserves indexed cost and extracted tool counts", async () => {
  const fetcher = vi.fn(async () => Response.json({ state: "available", projection }));
  vi.stubGlobal("fetch", fetcher);
  const result = (await loadRunTraces(report())).executions[0];
  expect(fetcher.mock.calls).toHaveLength(1);
  expect(fetcher).toHaveBeenCalledWith(expect.stringContaining("/observability/trials/trial-0/trace-metrics"), { signal: undefined });
  expect(result.metrics.cost_usd.value).toBe(.5);
  expect(result.metrics.trace_cost_usd.value).toBe(.4);
  expect(result.trace_steps).toEqual(projection.trace_steps);
  expect(result.inner_tools).toEqual(projection.inner_tools);
});

/** A slow request must not hold back already available chart measurements. */
it("publishes ready trials without waiting for a slow trial", async () => {
  let resolve!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => url.includes("trial-0") ? new Promise<Response>((done) => { resolve = done; }) : Promise.resolve(Response.json({ state: "available", projection }))));
  const progress = vi.fn();
  const loading = loadRunTraces(report(2), undefined, progress);
  await vi.waitFor(() => expect(progress).toHaveBeenCalled());
  expect(progress.mock.calls[0][0].executions.map((e: { trace_status: string }) => e.trace_status)).toEqual(["unavailable", "available"]);
  resolve(Response.json({ state: "available", projection }));
  await loading;
});

/** Cancellation must stop queued reads as well as reject active requests. */
it("cancels active work and never starts queued requests after cancellation", async () => {
  const controller = new AbortController();
  const fetcher = vi.fn((_url: string, { signal }: { signal: AbortSignal }) => new Promise<Response>((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true })));
  vi.stubGlobal("fetch", fetcher);
  const loading = loadRunTraces(report(8), controller.signal).catch((error) => error);
  await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
  controller.abort();
  expect(await loading).toBe(controller.signal.reason);
  expect(fetcher).toHaveBeenCalledTimes(4);
});

/** A trace outage must leave authoritative indexed measurements intact. */
it("retains indexed metrics and exposes a trace failure", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("outage", { status: 503 })));
  const row = (await loadRunTraces(report())).executions[0];
  expect(row.metrics.cost_usd.value).toBe(.5);
  expect(row.trace_error).toBe("Trace metrics could not be loaded");
  expect(row.trace_steps).toBeUndefined();
});

/** Round membership must work with or without jobs and reuse cached projections. */
it.each([true, false])("loads public round records in one request, job linked: %s", async (linked) => {
  const fetcher = vi.fn(async () => Response.json({ group: null, lineage: [], projections: linked ? { "11111111-1111-4111-8111-111111111111": projection } : {}, jobs: linked ? { job: { status: "succeeded", trial_ids: ["11111111-1111-4111-8111-111111111111"] } } : {},
    trials: { "11111111-1111-4111-8111-111111111111": { trial_id: "11111111-1111-4111-8111-111111111111", task_id: "22222222-2222-4222-8222-222222222222", exception_type: null, started_at: null, finished_at: null, cost_usd: null, task_name: "org/name", agent_name: "codex", model_name: "model", rewards: [], criterion_results: [] } }, tasks: {} }));
  vi.stubGlobal("fetch", fetcher);
  const result = await fetchTrialSetObservability("round", [], new AbortController().signal);
  expect(result.executions).toHaveLength(1);
  expect(result.executions[0].task_name).toBe("org/name");
  expect(result.executions[0].lineage).toBeUndefined();
  expect(result.executions[0].trace_steps).toEqual(linked ? projection.trace_steps : undefined);
  expect(result.executions[0].trace_status).toBe(linked ? "available" : "unavailable");
  await loadRunTraces(result);
  expect(fetcher).toHaveBeenCalledTimes(1);
});

/** Transient missing or changing evidence must produce an actionable trace state. */
it.each(["pending", "unavailable"])("exposes retryable %s trace reads", async (state) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ state })));
  const row = (await loadRunTraces(report())).executions[0];
  expect(row.trace_error).toContain("retry");
  expect(row.metrics.cost_usd.value).toBe(.5);
});

/** A failed read is asked once more and marked; a refusal or a trace with no figures is an answer. */
it.each<[string, () => Response | Promise<Response>, number, boolean]>([
  ["no connection", () => Promise.reject(new TypeError("Failed to fetch")), 2, true],
  ["a body that is no answer", () => new Response("<html>"), 2, true],
  ["500", () => new Response("", { status: 500 }), 2, true],
  ["503", () => new Response("", { status: 503 }), 2, true],
  ["504", () => new Response("", { status: 504 }), 2, true],
  ["429", () => new Response("", { status: 429 }), 2, true],
  ["pending", () => Response.json({ state: "pending" }), 2, true],
  ["401", () => new Response("", { status: 401 }), 1, true],
  ["403", () => new Response("", { status: 403 }), 1, false],
  ["404", () => new Response("", { status: 404 }), 1, false],
  ["unavailable", () => Response.json({ state: "unavailable" }), 1, false],
  ["over the size limit", () => Response.json({ state: "unavailable", reason: "projection_limit" }), 1, false],
])("asks and marks a trace read answered with %s", async (_answer, respond, asks, failed) => {
  const fetcher = vi.fn(async () => respond());
  vi.stubGlobal("fetch", fetcher);
  const row = (await loadRunTraces(report())).executions[0];
  expect(fetcher).toHaveBeenCalledTimes(asks);
  expect(row.trace_failed).toBe(failed);
});

/** A second try that answers leaves no mark. */
it("keeps the figures of a trace read that fails once", async () => {
  const fetcher = vi.fn(async () => Response.json({ state: "available", projection })).mockResolvedValueOnce(new Response("", { status: 503 }));
  vi.stubGlobal("fetch", fetcher);
  const row = (await loadRunTraces(report())).executions[0];
  expect(row.trace_steps).toEqual(projection.trace_steps);
  expect(row.trace_failed).toBe(false);
});

/** API-accepted null metadata must not hide a cold projection. */
it("accepts an available projection whose optional metadata is null", async () => {
  const fetcher = vi.fn(async () => Response.json({ state: "available", projection: { ...projection, trace_metadata: null } }));
  vi.stubGlobal("fetch", fetcher);
  const row = (await loadRunTraces(report())).executions[0];
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(row.trace_steps).toEqual(projection.trace_steps);
  expect(row.trace_failed).toBe(false);
});

/** A warm snapshot uses the same projection contract as a cold read. */
it("accepts null metadata on a warm snapshot projection", async () => {
  const id = "11111111-1111-4111-8111-111111111111";
  const snapshot = { group: null, lineage: [], jobs: { job: { status: "succeeded", trial_ids: [id] } }, tasks: {},
    projections: { [id]: { ...projection, trace_metadata: null } }, trials: { [id]: {
      trial_id: id, task_id: "22222222-2222-4222-8222-222222222222", exception_type: null, started_at: null, finished_at: null,
      cost_usd: .5, task_name: "org/name", agent_name: "codex", model_name: "model", rewards: [], criterion_results: [],
    } } };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(snapshot)));
  const row = (await fetchTrialSetObservability("round", [id], new AbortController().signal)).executions[0];
  expect(row.trace_status).toBe("available");
  expect(row.trace_steps).toEqual(projection.trace_steps);
});

/** An invalid first answer can recover without warning on its retry. */
it("keeps an available projection that answers after an invalid one", async () => {
  const fetcher = vi.fn(async () => Response.json({ state: "available", projection: { ...projection, trace_metadata: null } }))
    .mockResolvedValueOnce(Response.json({ state: "available", projection: null }));
  vi.stubGlobal("fetch", fetcher);
  const row = (await loadRunTraces(report())).executions[0];
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(row.trace_steps).toEqual(projection.trace_steps);
  expect(row.trace_failed).toBe(false);
});

/** A persistently invalid answer remains stale without rereading answered peers. */
it("retries an invalid available projection and reads it again on the next export", async () => {
  const { QueryClient } = await import("@tanstack/react-query");
  const { runTracesQuery } = await import("./run-traces-query");
  const client = new QueryClient(), indexed = report(2);
  let invalid = true;
  const fetcher = vi.fn(async (url: string) => Response.json(url.includes("trial-0")
    ? { state: "available", projection: invalid ? null : projection }
    : { state: "unavailable" }));
  vi.stubGlobal("fetch", fetcher);
  const query = () => runTracesQuery("owner", "run", "revision", indexed);
  const first = await client.fetchQuery(query());
  expect(fetcher).toHaveBeenCalledTimes(3);
  expect(first.executions.map((row) => row.trace_failed)).toEqual([true, false]);
  invalid = false;
  fetcher.mockClear();
  const second = await client.fetchQuery(query());
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][0]).toContain("trial-0/trace-metrics");
  expect(second.executions[0].trace_steps).toEqual(projection.trace_steps);
  expect(second.executions[0].trace_failed).toBe(false);
  client.clear();
});

/** Chart progress must not replace the complete report shared with exports. */
it("keeps exports waiting for the complete report while chart progress is published", async () => {
  const { QueryClient } = await import("@tanstack/react-query");
  const { runTracesQuery } = await import("./run-traces-query");
  const client = new QueryClient();
  let resolve!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => url.includes("trial-0") ? new Promise<Response>((done) => { resolve = done; }) : Promise.resolve(Response.json({ state: "available", projection }))));
  const indexed = report(2);
  const query = runTracesQuery("owner", "run", "revision", indexed, client);
  const loading = client.fetchQuery(query);
  await vi.waitFor(() => expect(client.getQueryData(query.progressKey)).toBeDefined());
  let exported = false;
  const exporting = client.fetchQuery(runTracesQuery("owner", "run", "revision", indexed)).then((value) => { exported = true; return value; });
  await Promise.resolve();
  expect(exported).toBe(false);
  resolve(Response.json({ state: "available", projection }));
  const result = await exporting;
  expect(result.executions.every((row) => row.trace_status === "available")).toBe(true);
  await loading;
  client.clear();
});

/** One invalid cached row must not discard valid peers or indexed measurements. */
it.each([
  { trace_metadata: { schema_version: "ATIF-v1.7", agent: "codex", version: 42, model: null } },
  { trace_metadata: { schema_version: "ATIF-v1.7", agent: "codex", version: null, model: { name: "model" } } },
  { step_metrics: { root: { turns: "invalid", tool_calls: 0 } } },
])("isolates a malformed warm projection and retries only its indexed trial: %j", async (malformed) => {
  const validId = "11111111-1111-4111-8111-111111111111";
  const invalidId = "22222222-2222-4222-8222-222222222222";
  const snapshot = { group: null, lineage: [], jobs: { job: { status: "succeeded", trial_ids: [validId, invalidId] } }, tasks: {},
    projections: { [validId]: projection, [invalidId]: { ...projection, ...malformed } },
    trials: Object.fromEntries([validId, invalidId].map((trial_id) => [trial_id, {
      trial_id, task_id: "33333333-3333-4333-8333-333333333333", exception_type: null, started_at: null, finished_at: null,
      cost_usd: .5, task_name: "org/name", agent_name: "codex", model_name: "model", rewards: [], criterion_results: [],
    }])),
  };
  const fetcher = vi.fn(async (url: string) => Response.json(url.endsWith("/trace-metrics") ? { state: "available", projection } : snapshot));
  vi.stubGlobal("fetch", fetcher);
  const indexed = await fetchTrialSetObservability("round", [], new AbortController().signal);
  expect(metricsReportSchema.safeParse(indexed).success).toBe(true);
  expect(indexed.executions).toHaveLength(2);
  const valid = indexed.executions.find((entry) => entry.trial_id === validId)!;
  const invalid = indexed.executions.find((entry) => entry.trial_id === invalidId)!;
  expect(valid.trace_status).toBe("available");
  expect(valid.trace_steps).toEqual(projection.trace_steps);
  expect(invalid.trace_status).toBe("unavailable");
  expect(invalid.trace_error).toContain("retry");
  expect(invalid.metrics.cost_usd.value).toBe(.5);
  expect(invalid.trace_metadata).toBeUndefined();
  expect(invalid.trace_steps).toBeUndefined();
  const recovered = (await loadRunTraces(indexed)).executions.find((entry) => entry.trial_id === invalidId)!;
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(fetcher).toHaveBeenLastCalledWith(expect.stringContaining(`/observability/trials/${invalidId}/trace-metrics`), { signal: undefined });
  expect(recovered.trace_status).toBe("available");
  expect(recovered.trace_error).toBeUndefined();
  expect(recovered.trace_steps).toEqual(projection.trace_steps);
  expect(recovered.metrics.cost_usd.value).toBe(.5);
});


/** A burst must allocate one partial report and finish without a stale timer update. */
it("coalesces burst completions before publishing and flushes the complete report immediately", async () => {
  vi.useFakeTimers();
  let resolveSlow!: (response: Response) => void;
  const fetcher = vi.fn((url: string) => url.includes("/trial-0/")
    ? new Promise<Response>((resolve) => { resolveSlow = resolve; })
    : Promise.resolve(Response.json({ state: "available", projection })));
  vi.stubGlobal("fetch", fetcher);
  const progress = vi.fn();
  const loading = loadRunTraces(report(200), undefined, progress);
  await vi.advanceTimersByTimeAsync(0);
  expect(fetcher).toHaveBeenCalledTimes(200);
  expect(progress).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(100);
  expect(progress).toHaveBeenCalledTimes(1);
  const partial = progress.mock.calls[0][0];
  expect(partial.executions.filter((row: { trace_status: string }) => row.trace_status === "available")).toHaveLength(199);
  resolveSlow(Response.json({ state: "available", projection }));
  const complete = await loading;
  expect(complete.executions.every((row) => row.trace_status === "available")).toBe(true);
  expect(progress).toHaveBeenCalledTimes(2);
  expect(progress).toHaveBeenLastCalledWith(complete);
  expect(partial.executions[0].trace_status).toBe("unavailable");
  expect(vi.getTimerCount()).toBe(0);
  await vi.advanceTimersByTimeAsync(1000);
  expect(progress).toHaveBeenCalledTimes(2);
});

/** An aborted load must never publish queued updates or late responses. */
it("clears queued progress on abort and ignores late responses from an aborted load", async () => {
  vi.useFakeTimers();
  const controller = new AbortController();
  let resolveSlow!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => url.includes("/trial-0/")
    ? new Promise<Response>((resolve) => { resolveSlow = resolve; })
    : Promise.resolve(Response.json({ state: "available", projection }))));
  const progress = vi.fn();
  const loading = loadRunTraces(report(2), controller.signal, progress).catch((error) => error);
  await vi.advanceTimersByTimeAsync(0);
  expect(vi.getTimerCount()).toBe(1);
  controller.abort();
  expect(vi.getTimerCount()).toBe(0);
  await vi.advanceTimersByTimeAsync(1000);
  expect(progress).not.toHaveBeenCalled();
  resolveSlow(Response.json({ state: "available", projection }));
  expect(await loading).toBe(controller.signal.reason);
  expect(vi.getTimerCount()).toBe(0);
  expect(progress).not.toHaveBeenCalled();
});

/** A permanent chart-size refusal must not masquerade as evidence still loading. */
it("retains indexed metrics and explains a projection size refusal without suggesting evidence is pending", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ state: "unavailable", reason: "projection_limit" })));
  const row = (await loadRunTraces(report())).executions[0];
  expect(row.trace_error).toBe("Some traces are malformed or exceed chart limits. Raw evidence remains available.");
  expect(row.metrics.cost_usd.value).toBe(.5);
  expect(row.trace_steps).toBeUndefined();
});

/** Snapshot admission errors must retain their specific type and evidence guidance. */
it("explains snapshot size refusals without hiding raw evidence access", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("bounded snapshot", { status: 413 })));
  const loading = fetchTrialSetObservability("round", [], new AbortController().signal);
  await expect(loading).rejects.toBeInstanceOf(ObservabilitySizeError);
  await expect(loading).rejects.toThrow(
    "This run is too large for interactive charts. Raw trial evidence remains available.",
  );
});

/** Step counts follow recorded names, with root fallback only for one declared step. */
it.each([
  {
    name: "matches reordered named metrics and leaves a missing step unchanged",
    names: ["review", "edit", "verify"],
    stepMetrics: { verify: { turns: 5, tool_calls: 6 }, review: { turns: 1, tool_calls: 2 }, root: { turns: 40, tool_calls: 50 } },
    counts: [[1, 2], [7, 9], [5, 6]],
  },
  {
    name: "uses root metrics for one declared step",
    names: ["review"],
    stepMetrics: { root: { turns: 3, tool_calls: 4 } },
    counts: [[3, 4]],
  },
  {
    name: "prefers named metrics over the single-step root fallback",
    names: ["review"],
    stepMetrics: { root: { turns: 40, tool_calls: 50 }, review: { turns: 0, tool_calls: 0 } },
    counts: [[0, 0]],
  },
])("enriches indexed steps: $name", async ({ names, stepMetrics, counts }) => {
  const indexed = report();
  const steps = names.map((step_name) => ({
    step_name, status: "succeeded", exception_type: null,
    input_tokens: 100, output_tokens: 10, cached_tokens: 80, cost_usd: 0.2,
    agent_seconds: 5, verifier_seconds: 2, rewards: { reward: 1 }, turns: 7, tool_calls: 9,
  }));
  indexed.executions[0].steps = steps;
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    state: "available", projection: { ...projection, step_metrics: stepMetrics },
  })));

  const enriched = await loadRunTraces(indexed);

  expect(enriched.executions[0].steps).toEqual(steps.map((step, index) => ({
    ...step, turns: counts[index][0], tool_calls: counts[index][1],
  })));
  expect(indexed.executions[0].steps).toEqual(steps);
  expect(enriched.executions[0].trace_status).toBe("available");
  expect(metricsReportSchema.safeParse(enriched).success).toBe(true);
});

/** Jobless round members retain measurements without requests to an unreadable trace route. */
it("loads linked round traces while leaving jobless members unavailable without retry errors", async () => {
  const linked = "11111111-1111-4111-8111-111111111111";
  const jobless = "22222222-2222-4222-8222-222222222222";
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes(`/trials/${linked}/`)) return Response.json({ state: "available", projection });
    if (url.includes("/trace-metrics")) return new Response("No readable job", { status: 404 });
    return Response.json({ group: null, lineage: [], projections: {}, tasks: {},
      jobs: { job: { status: "succeeded", trial_ids: [linked] } },
      trials: Object.fromEntries([linked, jobless].map((trial_id) => [trial_id, {
        trial_id, task_id: "33333333-3333-4333-8333-333333333333", task_name: "org/task",
        agent_name: "codex", model_name: "model", exception_type: null, started_at: null, finished_at: null,
        cost_usd: .5, n_input_tokens: 100, reward: .75,
        rewards: [{ dimension: "reward", value: .75, status: "scored", error: null }], criterion_results: [],
      }])),
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const indexed = metricsReportSchema.parse(await fetchTrialSetObservability("round", [], new AbortController().signal));

  const enriched = await loadRunTraces(indexed);

  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(fetcher).toHaveBeenLastCalledWith(expect.stringContaining(`/trials/${linked}/trace-metrics`), { signal: undefined });
  expect(enriched.executions.find((entry) => entry.trial_id === linked)?.trace_status).toBe("available");
  const retained = enriched.executions.find((entry) => entry.trial_id === jobless)!;
  expect(retained).toMatchObject({ trial_id: jobless, task_name: "org/task", outcome: "scored", reward: .75,
    trace_readable: false, trace_status: "unavailable", metrics: { cost_usd: { value: .5 }, input_tokens: { value: 100 } } });
  expect(retained.trace_error).toBeUndefined();
});

/** Trace enrichment merges ATIF v2 fields without overwriting covered indexed measurements or detail. */
it("preserves covered indexed metrics and detail while filling uncovered v2 trace-metrics fields", async () => {
  const base = report();
  base.executions[0].detail = {
    credential_source: "platform", reported_agent: "codex", reported_agent_version: null, resolved_model: null,
    estimated_cost_usd: null, estimate_coverage: null, pricing_basis: null, setup_seconds: 12, agent_setup_seconds: null,
    verifier_seconds: null, gateway_requests: null, gateway_failed_requests: null, failure_reason: null,
    repo: "indexed/repo",
  };
  base.executions[0].metrics = {
    ...base.executions[0].metrics,
    cache_write_tokens: { value: 500, source: "indexed trial", covered: 1, eligible: 1 },
    reasoning_tokens: { value: null, source: "indexed trial", covered: 0, eligible: 1 },
    ttft_p50_ms: { value: 110, source: "indexed trial", covered: 1, eligible: 1 },
    ttft_p90_ms: { value: null, source: "indexed trial", covered: 0, eligible: 1 },
  };
  const v2Projection = {
    ...projection,
    trace_metadata: { schema_version: "ATIF-v2.0", agent: "codex", version: "0.180.0", model: "gpt-6",
      document_type: "trajectories", repo: "trace/repo", branch: "feat/v2", commit: "1234567", sandbox_mode: "docker" },
    trace_steps: [{ turn: 1, input_tokens: 100, output_tokens: 20, cached_tokens: 40, cost_usd: 0.01,
      cache_write_tokens: 999, reasoning_tokens: 80, ttft_ms: 150, duration_ms: 900, tool_duration_ms: 250, tool_errors: 1, model: "gpt-6", at: "2026-10-13T00:00:00Z" }],
    metrics: {
      cache_write_tokens: { value: 999, source: "ATIF step metrics extra", covered: 1, eligible: 1 },
      reasoning_tokens: { value: 80, source: "ATIF step metrics extra", covered: 1, eligible: 1 },
      ttft_p50_ms: { value: 250, source: "the CLI's saved session", covered: 2, eligible: 3 },
      ttft_p90_ms: { value: 420, source: "the CLI's saved session", covered: 2, eligible: 3 },
      tool_errors: { value: 1, source: "ATIF v2 actions", covered: 4, eligible: 4 },
      tool_duration_ms: { value: 750, source: "ATIF v2 actions", covered: 4, eligible: 4 },
      compaction_count: { value: 1, source: "ATIF v2 steps", covered: 1, eligible: 1 },
    },
    action_counts: { shell: 3, file_edit: 1 },
    exit_codes: { "0": 2, "1": 1 },
  };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ state: "available", projection: v2Projection })));

  const enriched = (await loadRunTraces(base)).executions[0];

  expect(enriched.metrics.cache_write_tokens).toEqual({ value: 500, source: "indexed trial", covered: 1, eligible: 1 });
  expect(enriched.metrics.ttft_p50_ms).toEqual({ value: 110, source: "indexed trial", covered: 1, eligible: 1 });
  expect(enriched.metrics.reasoning_tokens).toEqual({ value: 80, source: "ATIF step metrics extra", covered: 1, eligible: 1 });
  expect(enriched.metrics.ttft_p90_ms).toEqual({ value: 420, source: "the CLI's saved session", covered: 2, eligible: 3 });
  expect(enriched.metrics.compaction_count).toEqual({ value: 1, source: "ATIF v2 steps", covered: 1, eligible: 1 });
  expect(enriched.action_counts).toEqual({ shell: 3, file_edit: 1 });
  expect(enriched.exit_codes).toEqual({ "0": 2, "1": 1 });
  expect(enriched.trace_steps?.[0]).toMatchObject({ cache_write_tokens: 999, reasoning_tokens: 80, ttft_ms: 150, tool_duration_ms: 250 });
  expect(enriched.detail).toMatchObject({ credential_source: "platform", setup_seconds: 12, repo: "indexed/repo", branch: "feat/v2", commit: "1234567", sandbox_mode: "docker" });
});
