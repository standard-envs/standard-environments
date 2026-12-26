import { QueryClient } from "@tanstack/react-query";
import { analysesQuery } from "./analysis-queries";
import { afterEach, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";

import {
  AnalysisActionError,
  AnalysisLaunchError,
  analysisCursor,
  analyzedTarget,
  cancelAnalysis,
  deleteAnalysis,
  fetchAnalyses,
  fetchAnalysis,
  fetchAnalysisLaunchOptions,
  fetchBenchmarkAnalyses,
  launchAnalysis,
  previewAnalysisDeletion,
  targetQuery,
} from "./analyses-client";

afterEach(() => vi.unstubAllGlobals());

/** A round analysis as `GET /analyses?round_id=` writes it, with launch fields. */
function wire(overrides: Record<string, unknown>) {
  return {
    analysis_id: "9dda597c-061c-47e5-8280-c8e062e111c1",
    target_kind: "round",
    round_id: "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d",
    round_revision: 1,
    current_revision: 1,
    stale: false,
    group_id: null,
    job_ids: [],
    file_count: 7,
    unpacked_bytes: 2048,
    status: "ready",
    agent: null,
    error: null,
    producer: "run-analysis@0.3.0",
    model: null,
    author: "Dev Contributor",
    created_at: "2026-10-10T20:00:00+00:00",
    ...overrides,
  };
}

it("lists a round whose newest analysis is an in-app launch still running", async () => {
  const queued = wire({
    analysis_id: "d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
    file_count: null,
    unpacked_bytes: null,
    status: "queued",
    agent: "claude-code",
  });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify([queued, wire({})]), { status: 200 })),
  );

  const analyses = await fetchAnalyses({ kind: "round", roundId: "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d" });

  expect(analyses.map((analysis) => [analysis.status, analysis.fileCount, analysis.agent])).toEqual([
    ["queued", null, "claude-code"],
    ["ready", 7, null],
  ]);
});

it("reads a run's token counts, and none for an upload", async () => {
  const run = wire({ input_tokens: 1200, cached_input_tokens: 800, output_tokens: 90 });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify([run, wire({})]), { status: 200 })));

  const analyses = await fetchAnalyses({ kind: "round", roundId: "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d" });

  expect(analyses.map((analysis) => analysis.tokens)).toEqual([
    { input: 1200, cachedInput: 800, output: 90 },
    null,
  ]);
});

it("lists benchmark analyses with dataset_id or custom_benchmark_id, limit and cursor", async () => {
  const id = "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d";
  const first = wire({ target_kind: "jobs", round_id: null, round_revision: null, current_revision: null });
  const fetch = vi.fn().mockImplementation(
    async () => new Response(JSON.stringify([first]), { status: 200 }),
  );
  vi.stubGlobal("fetch", fetch);

  const page = await fetchBenchmarkAnalyses({ kind: "custom", id }, { limit: 51 });
  const cursor = analysisCursor(page[0]);
  await fetchBenchmarkAnalyses({ kind: "dataset", id }, { limit: 51, cursor });

  expect(fetch.mock.calls[0][0]).toBe(`/api/ge/analyses?custom_benchmark_id=${id}&limit=51`);
  expect(fetch.mock.calls[1][0]).toBe(
    `/api/ge/analyses?dataset_id=${id}&limit=51&cursor=${encodeURIComponent(cursor)}`,
  );
});

it("reads a jobs target from the request body, with no job id in the URL", async () => {
  const jobs = Array.from({ length: 362 }, (_, index) => `00000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`);
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify([wire({
    target_kind: "jobs", round_id: null, round_revision: null, current_revision: null, job_ids: jobs,
  })]), { status: 200 }));
  vi.stubGlobal("fetch", fetch);

  const listed = await fetchAnalyses({ kind: "jobs", jobIds: jobs });

  const [url, init] = fetch.mock.calls[0] as [string, RequestInit];
  expect(url).toBe("/api/ge/analyses/by-jobs");
  expect(url).not.toContain("job_id");
  expect(init.method).toBe("POST");
  expect(JSON.parse(String(init.body))).toEqual({ job_ids: jobs });
  expect(listed).toHaveLength(1);
});

it("asks for a run group's comparisons on the list route", async () => {
  const groupId = "5b1e9d7a-3c42-4f8e-a6d1-2e9b7c4f0a13";
  const fetch = vi.fn().mockImplementation(async () => new Response(JSON.stringify([]), { status: 200 }));
  vi.stubGlobal("fetch", fetch);

  await fetchAnalyses({ kind: "run_group", groupId }, undefined, true);

  expect(String(fetch.mock.calls[0][0])).toBe(`/api/ge/analyses?group_id=${groupId}&comparisons=true`);
});

it("refuses a jobs target the caller cannot read as a dataset error", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ detail: "no job a1a1a1a1-0000-4000-8000-000000000001" }), { status: 404 }),
  ));

  const refused = fetchAnalyses({ kind: "jobs", jobIds: ["a1a1a1a1-0000-4000-8000-000000000001"] });

  await expect(refused).rejects.toBeInstanceOf(DatasetRequestError);
  await expect(refused).rejects.toMatchObject({ status: 404, message: "no job a1a1a1a1-0000-4000-8000-000000000001" });
});

it("names a jobs target once per job, and a launch posts the target alone", async () => {
  const fetch = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(wire({ target_kind: "jobs", round_id: null, status: "queued" })), {
      status: 202,
    }),
  );
  vi.stubGlobal("fetch", fetch);

  expect(targetQuery({ kind: "jobs", jobIds: ["a", "b"] }).toString()).toBe("job_id=a&job_id=b");
  await launchAnalysis({ kind: "jobs", jobIds: ["a", "b"] });

  const [url, init] = fetch.mock.calls[0];
  expect(url).toBe("/api/ge/analyses/launch");
  // The agent, model and credential are the admin's; a launch names only its target.
  expect(JSON.parse(init.body)).toEqual({ job_ids: ["a", "b"] });
});

it("launches a row on its own trials and lists only reports of that exact trial set", async () => {
  const jobs = ["a1a1a1a1-0000-4000-8000-000000000001"];
  const luna = "b2b2b2b2-0000-4000-8000-000000000002";
  const astra = "c3c3c3c3-0000-4000-8000-000000000003";
  const read = (trialIds: string[]) =>
    wire({ target_kind: "jobs", round_id: null, round_revision: null, current_revision: null, job_ids: jobs, trial_ids: trialIds });
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify([read([luna]), read([astra]), read([])]), { status: 200 }))
    .mockResolvedValueOnce(new Response(JSON.stringify(read([luna])), { status: 202 }));
  vi.stubGlobal("fetch", fetch);
  const row = { kind: "jobs", jobIds: jobs, trialIds: [luna] } as const;

  const listed = await fetchAnalyses(row);
  await launchAnalysis(row);

  // Another model's row and the whole jobs share these jobs but are not this row's report.
  expect(listed.map((entry) => analyzedTarget(entry, row))).toEqual([true, false, false]);
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ job_ids: jobs, trial_ids: [luna] });
});

it("carries a refused launch's message and code", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: { code: "not_set_up", message: "Not set up." } }), {
        status: 409,
      }),
    ),
  );

  const refused = launchAnalysis({ kind: "run_group", groupId: "g" });

  await expect(refused).rejects.toMatchObject({ message: "Not set up.", code: "not_set_up" });
});

it("names each target kind on the list route, and cancels one analysis by id", async () => {
  const roundId = "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d";
  const groupId = "5b1e9d7a-3c42-4f8e-a6d1-2e9b7c4f0a13";
  expect(targetQuery({ kind: "round", roundId }).toString()).toBe(`round_id=${roundId}`);
  expect(targetQuery({ kind: "run_group", groupId }).toString()).toBe(`group_id=${groupId}`);

  const fetch = vi.fn(async () => new Response(JSON.stringify([]), { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  await fetchAnalyses({ kind: "run_group", groupId });
  expect(String((fetch.mock.calls[0] as unknown[])[0])).toBe(`/api/ge/analyses?group_id=${groupId}`);

  fetch.mockResolvedValue(new Response(JSON.stringify(wire({ status: "queued" })), { status: 202 }));
  await cancelAnalysis("9dda597c-061c-47e5-8280-c8e062e111c1");
  const [url, init] = fetch.mock.calls[1] as unknown as [string, RequestInit];
  expect(url).toBe("/api/ge/analyses/9dda597c-061c-47e5-8280-c8e062e111c1/cancel");
  expect(init.method).toBe("POST");
});

it("reads why the caller may not launch", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({ plugin: "run-analysis", version: "0.3.0", targets: ["round", "jobs"], refusal: "admins_only" }),
        { status: 200 },
      ),
    ),
  );

  expect(await fetchAnalysisLaunchOptions()).toEqual({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "jobs"],
    refusal: "admins_only",
  });
});

it("opts in to an empty answer for a named chat plugin", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetch);
  expect(await fetchAnalysisLaunchOptions(undefined, "trace-to-skill", true)).toBeNull();
  expect(fetch.mock.calls[0][0]).toBe("/api/ge/analyses/launch-options?plugin=trace-to-skill&empty_if_absent=true");
});

it.each([
  ["server failure", new Response(JSON.stringify({ detail: "down" }), { status: 503 })],
  ["malformed success", new Response("null", { status: 200 })],
])("does not treat %s as a missing plugin", async (_description, response) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response));
  await expect(fetchAnalysisLaunchOptions(undefined, "trace-to-skill", true)).rejects.toThrow();
});

// Next supports Safari 16.4 and Chrome 111, which have no URLSearchParams.size.
it.each([true, false])("sends the chat plugin's query without URLSearchParams.size (size: %s)", /** Sends the chat plugin's query whether or not URLSearchParams.size exists. */ async (sized) => {
  const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
  if (!sized) Reflect.deleteProperty(URLSearchParams.prototype, "size");
  try {
    const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetch);
    expect(await fetchAnalysisLaunchOptions(undefined, "trace-to-skill", true)).toBeNull();
    expect(fetch.mock.calls[0][0]).toBe("/api/ge/analyses/launch-options?plugin=trace-to-skill&empty_if_absent=true");
  } finally {
    Object.defineProperty(URLSearchParams.prototype, "size", size);
  }
});

it("leaves the default Analyze request unchanged", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ plugin: "run-analysis", version: "0.3.0", targets: [], refusal: null }), { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  expect((await fetchAnalysisLaunchOptions()).plugin).toBe("run-analysis");
  expect(fetch.mock.calls[0][0]).toBe("/api/ge/analyses/launch-options");
});

it("previews and confirms a delete on the analysis's own routes", async () => {
  const id = "8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10";
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({
      preview_token: "t", analysis_ids: [id], comparisons: 2, cleared_followups: 1,
    }), { status: 200 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ deleted_analysis_ids: [id] }), { status: 200 }));
  vi.stubGlobal("fetch", fetch);

  const preview = await previewAnalysisDeletion(id);
  const deleted = await deleteAnalysis(id, preview.previewToken);

  expect(preview).toEqual({ analysisIds: [id], previewToken: "t", comparisons: 2, clearedFollowups: 1 });
  expect(deleted).toEqual([id]);
  expect(fetch.mock.calls[0][0]).toMatch(new RegExp(`/analyses/${id}/delete/preview$`));
  expect(fetch.mock.calls[0][1]).toMatchObject({ method: "POST" });
  expect(fetch.mock.calls[1][0]).toMatch(new RegExp(`/analyses/${id}/delete$`));
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ preview_token: "t" });
});

it("carries a refused delete's message and code", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    detail: { code: "stale", message: "what this delete removes has changed; preview it again" },
  }), { status: 409 })));

  const refused = deleteAnalysis("8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10", "t");

  await expect(refused).rejects.toMatchObject({ code: "stale", message: "what this delete removes has changed; preview it again" });
});


it("preserves an absent analysis response status for deletion recovery", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "not found" }), { status: 404 })));
  await expect(previewAnalysisDeletion("8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10")).rejects.toMatchObject({ status: 404 });
});


it("keeps the launch error export as the same action error constructor", () => {
  const error = new AnalysisActionError("gone", null, 404);
  expect(error.name).toBe("AnalysisLaunchError");
  expect(error).toBeInstanceOf(AnalysisLaunchError);
  expect(AnalysisLaunchError).toBe(AnalysisActionError);
  expect(error.status).toBe(404);
});

/** The detail no longer lists files; fetchAnalysis walks /files a page at a time. */
it("assembles an analysis's files by walking the paged files route", async () => {
  const pages: Record<string, unknown> = {
    "": { files: [{ path: "SUMMARY.md", digest: "sha256:a", size_bytes: 3 }], next: "SUMMARY.md" },
    "SUMMARY.md": { files: [{ path: "sections/a.md", digest: "sha256:b", size_bytes: 4 }], next: null },
  };
  const fetch = vi.fn(async (url: string) => {
    const parsed = new URL(url, "http://test");
    if (parsed.pathname.endsWith("/files")) {
      return new Response(JSON.stringify(pages[parsed.searchParams.get("after") ?? ""]), { status: 200 });
    }
    return new Response(JSON.stringify({ ...wire({}), entry_file: "SUMMARY.md" }), { status: 200 });
  });
  vi.stubGlobal("fetch", fetch);

  const detail = await fetchAnalysis("9dda597c-061c-47e5-8280-c8e062e111c1");

  expect(detail.files.map((file) => [file.path, file.directory, file.sizeBytes])).toEqual([
    ["SUMMARY.md", false, 3],
    ["sections/a.md", false, 4],
  ]);
});

/** Review (#1141): files read in parallel with the detail could miss a report filed between them. */
it("reads files only after the detail says the analysis is ready", async () => {
  const fetch = vi.fn(async (url: string) => {
    if (new URL(url, "http://test").pathname.endsWith("/files")) {
      return new Response(JSON.stringify({ files: [], next: null }), { status: 200 });
    }
    return new Response(JSON.stringify({ ...wire({ status: "queued" }), entry_file: "SUMMARY.md" }), { status: 200 });
  });
  vi.stubGlobal("fetch", fetch);

  const detail = await fetchAnalysis("9dda597c-061c-47e5-8280-c8e062e111c1");

  expect(detail.status).toBe("queued");
  expect(fetch.mock.calls.some(([url]) => String(url).includes("/files"))).toBe(false);
});

it(
  "maps evaluated task and configuration fields on jobs analysis detail",
  /** Verify fetchAnalysis maps evaluated task and harness/model fields onto AnalysisDetail. */
  async () => {
    const taskId = "8ca7e721-7925-43ec-8b50-3c368cdccfc8";
    const jobId = "2a07e380-8e5d-4365-8277-771c07f81f06";
    /** Return a jobs-analysis detail response carrying evaluated target metadata. */
    const mockFetch = async () =>
      new Response(
        JSON.stringify({
          ...wire({ target_kind: "jobs", round_id: null, round_revision: null, current_revision: null, job_ids: [jobId] }),
          task_id: taskId,
          task_name: "dev-admin/remotion-video-gen-patched-fork",
          target_agent: "codex",
          target_model: "gpt-6.2-sol",
          entry_file: "SUMMARY.md",
        }),
        { status: 200 },
      );
    vi.stubGlobal("fetch", vi.fn(mockFetch));

    const detail = await fetchAnalysis("9dda597c-061c-47e5-8280-c8e062e111c1", undefined, { withFiles: false });

    expect(detail.taskId).toBe(taskId);
    expect(detail.taskName).toBe("dev-admin/remotion-video-gen-patched-fork");
    expect(detail.targetAgent).toBe("codex");
    expect(detail.targetModel).toBe("gpt-6.2-sol");
  },
);

/** The RandomBench model page opens sixteen histories in one render. */
it("posts the union of 5,838 jobs once and keeps each row's trial matches", async () => {
  const client = new QueryClient();
  const jobs = Array.from({ length: 5838 }, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, "0")}`);
  const targets = Array.from({ length: 16 }, (_, i) => ({
    kind: "jobs" as const, jobIds: jobs.slice(i * 365, (i + 1) * 365), trialIds: [jobs[i]],
  }));
  const reports = targets.slice(0, 6).map(({ jobIds, trialIds }, i) => wire({
    analysis_id: jobs[20 + i], target_kind: "jobs", round_id: null, round_revision: null,
    current_revision: null, job_ids: jobIds, trial_ids: i === 1 ? [] : trialIds,
  }));
  const fetch = vi.fn().mockResolvedValue(Response.json(reports));
  vi.stubGlobal("fetch", fetch);
  const histories = await Promise.all(targets.map((target) => client.fetchQuery(analysesQuery("reader", target))));
  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, init] = fetch.mock.calls[0];
  expect([url, init.method, JSON.parse(init.body)]).toEqual(["/api/ge/analyses/by-jobs", "POST", { job_ids: jobs }]);
  expect(histories.map((rows) => rows.length)).toEqual([1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
  expect(histories.flatMap((rows, i) => rows.filter((row) => analyzedTarget(row, targets[i]))
    .map((row) => row.analysisId))).toEqual([jobs[20], jobs[22], jobs[23], jobs[24], jobs[25]]);
  client.clear();
});

/** A malformed report only breaks its row, and that row can be read again. */
it("isolates malformed reports and recovers after a fresh read", async () => {
  const client = new QueryClient();
  const [left, right] = ["0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d", "d893d2a4-d46d-4ef8-9141-81295a8f8bf8"];
  const bad = { target_kind: "jobs", job_ids: [right] };
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([bad]))
    .mockResolvedValueOnce(Response.json([])).mockResolvedValueOnce(Response.json([bad]))
    .mockResolvedValueOnce(Response.json([]));
  vi.stubGlobal("fetch", fetch);
  const first = analysesQuery("reader", { kind: "jobs", jobIds: [left] });
  const second = analysesQuery("reader", { kind: "jobs", jobIds: [right] });
  const results = await Promise.allSettled([client.fetchQuery(first), client.fetchQuery(second)]);
  expect(results.map((r) => r.status)).toEqual(["fulfilled", "rejected"]);
  expect(client.getQueryData(second.queryKey)).toBeUndefined();
  expect(await client.fetchQuery(second)).toEqual([]);
  expect(fetch).toHaveBeenCalledTimes(4);
  client.clear();
});
