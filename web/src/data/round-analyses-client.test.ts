import { afterEach, expect, it, vi } from "vitest";

import { fetchRoundAnalyses } from "./round-analyses-client";

afterEach(() => vi.unstubAllGlobals());

/** A round analysis as `GET /rounds/{id}/analyses` writes it, with launch fields. */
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
    job_id: null,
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
    job_id: "5f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
    agent: "claude-code",
  });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify([queued, wire({})]), { status: 200 })),
  );

  const analyses = await fetchRoundAnalyses("0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d");

  expect(analyses.map((analysis) => analysis.fileCount)).toEqual([null, 7]);
});
