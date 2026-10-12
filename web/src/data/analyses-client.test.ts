import { afterEach, expect, it, vi } from "vitest";

import {
  cancelAnalysis,
  fetchAnalyses,
  fetchAnalysisLaunchOptions,
  launchAnalysis,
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
