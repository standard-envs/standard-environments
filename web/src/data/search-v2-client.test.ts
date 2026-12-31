import { afterEach, describe, expect, it, vi } from "vitest";

import {
  buildRankedSearchParams,
  isSearchUnavailableError,
  isStaleSearchCursorError,
  RankedSearchError,
  searchBenchmarks,
  searchTasks,
} from "./search-v2-client";

const datasetId = "979c1c16-8453-4c93-87b0-b7442c49923e";
const taskId = "24294cdf-523b-4b5f-b9b8-fc7f64d483a8";
const empiricalMetrics = {
  source: "internal_ge",
  model_count: 2,
  strongest_score: 0.8,
  weakest_score: 0.4,
  mean_score: 0.6,
  difficulty_band: "medium",
  typical_runtime_sec: 7,
};
const page = {
  total: 2,
  facets: {
    apps: { slack: 1 },
    mcps: { communications: 1 },
    domains: { office: 1 },
    capabilities: { "office.automation": 1 },
    difficulty: { easy: 1 },
    empirical_difficulty: { medium: 1 },
    runtime: { "7.0": 1 },
  },
  revision: {
    binding: { manifest_digest: "sha256:test", content_generation: 5, access_generation: 7 },
    rebuild_reason: "content_generation_advanced",
  },
  next_cursor: "next+/=",
};
const benchmarkPage = {
  ...page,
  items: [{
    dataset_id: datasetId,
    matching_task_count: 2,
    visible_member_count: 4,
    reason: { kind: "member", fields: ["keywords"] },
    empirical_metrics: { ...empiricalMetrics, scored_task_count: 2, total_task_count: 4 },
  }],
};
const taskPage = {
  ...page,
  total: 1,
  next_cursor: null,
  items: [{
    task_id: taskId,
    digest: "sha256:task",
    score: 1.25,
    reason: { kind: "filter", fields: [] },
    runtime: { runs: 3, median_seconds: 0, p90_seconds: 1.75, timing: null, lineage: null },
    empirical_metrics: empiricalMetrics,
    name: "post-announcement",
    title: "Post an announcement",
    apps: ["slack"],
    mcps: ["communications"],
    declared_difficulty: "easy",
    benchmark_id: datasetId,
    benchmark_name: "studio/communications",
  }],
};

afterEach(() => vi.unstubAllGlobals());

describe("buildRankedSearchParams", () => {
  it("serializes the scope, repeated axes, runtime bounds and opaque cursor", () => {
    const params = buildRankedSearchParams({
      q: "Slack + sheets",
      appSlug: ["slack", "google_sheets"],
      mcp: ["slack", "sheets"],
      domain: ["office", "engineering"],
      capability: ["office.automation", "office.reporting"],
      difficulty: ["easy", "hard"],
      empiricalDifficulty: ["medium", "hard"],
      minRuntimeSec: 0,
      maxRuntimeSec: 17.5,
      limit: 3,
      cursor: "+opaque/=",
    }, datasetId);

    expect([...params]).toEqual([
      ["q", "Slack + sheets"],
      ["app_slug", "slack"], ["app_slug", "google_sheets"],
      ["mcp", "slack"], ["mcp", "sheets"],
      ["domain", "office"], ["domain", "engineering"],
      ["capability", "office.automation"], ["capability", "office.reporting"],
      ["difficulty", "easy"], ["difficulty", "hard"],
      ["empirical_difficulty", "medium"], ["empirical_difficulty", "hard"],
      ["min_runtime_sec", "0"], ["max_runtime_sec", "17.5"],
      ["limit", "3"], ["cursor", "+opaque/="], ["dataset_id", datasetId],
    ]);
  });

  it.each([
    [Number.NaN, Number.POSITIVE_INFINITY],
    [-1, null],
  ])("omits empty or invalid optional filters (%s, %s)", (minRuntimeSec, maxRuntimeSec) => {
    const params = buildRankedSearchParams({
      q: "", appSlug: [""], mcp: [], empiricalDifficulty: [" "], cursor: null, minRuntimeSec, maxRuntimeSec,
    }, "");
    expect(params.toString()).toBe("");
  });
});

describe("ranked search", () => {
  it("reads a typed benchmark page and sends its cursor to the benchmark route", async () => {
    const fetcher = vi.fn(async () => Response.json(benchmarkPage));
    vi.stubGlobal("fetch", fetcher);
    const query = { datasetId, cursor: page.next_cursor };

    await expect(searchBenchmarks(query)).resolves.toEqual(benchmarkPage);
    expect(fetcher).toHaveBeenCalledWith(
      "/api/ge/search/benchmarks?cursor=next%2B%2F%3D",
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("requests a benchmark page without summaries for Zero hydration", async () => {
    const result = { ...benchmarkPage, items: [{ ...benchmarkPage.items[0], empirical_metrics: null }] };
    const fetcher = vi.fn(async () => Response.json(result));
    vi.stubGlobal("fetch", fetcher);
    const { signal } = new AbortController();

    await expect(searchBenchmarks({ q: "mail", omitDisplayMetrics: true }, { signal })).resolves.toEqual(result);
    expect(fetcher).toHaveBeenCalledWith(
      "/api/ge/search/benchmarks?q=mail&omit_display_metrics=true",
      expect.objectContaining({ method: "GET", signal }),
    );
  });

  it("reads a typed task page and forwards its scope and signal", async () => {
    const fetcher = vi.fn(async () => Response.json(taskPage));
    vi.stubGlobal("fetch", fetcher);
    const { signal } = new AbortController();

    await expect(searchTasks({ datasetId }, { signal })).resolves.toEqual(taskPage);
    expect(fetcher).toHaveBeenCalledWith(
      `/api/ge/search/tasks?dataset_id=${datasetId}`,
      expect.objectContaining({ method: "GET", signal }),
    );
  });

  it("rejects a success payload that omits the revision", async () => {
    vi.stubGlobal("fetch", async () => Response.json({ ...benchmarkPage, revision: undefined }));

    await expect(searchBenchmarks({})).rejects.toHaveProperty("name", "ZodError");
  });

  it.each([
    { status: 400, detail: { code: "invalid_cursor", message: "Invalid cursor" }, code: "invalid_cursor", message: "Invalid cursor" },
    { status: 409, detail: { code: "stale_cursor", message: "Restart at page one" }, code: "stale_cursor", message: "Restart at page one" },
    { status: 503, detail: { code: "search_unavailable", message: "Index unavailable" }, code: "search_unavailable", message: "Index unavailable" },
    { status: 401, detail: "Invalid credential", code: "unauthorized", message: "Invalid credential" },
    { status: 422, detail: [{ msg: "Limit must be positive" }], code: "validation_error", message: "Limit must be positive" },
    { status: 503, detail: "Sign-in unavailable", code: "unknown", message: "Sign-in unavailable" },
    { status: 503, detail: { code: "stale_cursor", message: "Wrong status" }, code: "unknown", message: "Wrong status" },
  ])("classifies HTTP $status with detail $detail as $code", async ({ status, detail, code, message }) => {
    vi.stubGlobal("fetch", async () => Response.json({ detail }, { status }));

    const error = await searchTasks({}).catch((error: unknown) => error);
    expect(error).toBeInstanceOf(RankedSearchError);
    expect(error).toMatchObject({ status, code, message });
    expect(isStaleSearchCursorError(error)).toBe(code === "stale_cursor");
    expect(isSearchUnavailableError(error)).toBe(code === "search_unavailable");
  });

  it("classifies a non-JSON refusal by its HTTP status", async () => {
    vi.stubGlobal("fetch", async () => new Response("Unauthorized", { status: 401 }));

    await expect(searchTasks({})).rejects.toMatchObject({
      status: 401, code: "unauthorized", message: "Ranked search request failed with HTTP 401",
    });
  });

  it("preserves cancellation while reading an HTTP error body", async () => {
    const cancelled = new DOMException("The request was aborted", "AbortError");
    const response = new Response(null, { status: 503 });
    vi.spyOn(response, "json").mockRejectedValue(cancelled);
    vi.stubGlobal("fetch", async () => response);

    await expect(searchTasks({})).rejects.toBe(cancelled);
  });
});
