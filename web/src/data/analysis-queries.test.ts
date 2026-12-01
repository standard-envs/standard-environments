import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import * as api from "./analyses-client";
import { analysisQuery } from "./analysis-queries";

/** A ready retained report with the capabilities the detail API returns. */
function detail(overrides: Partial<api.AnalysisDetail> = {}): api.AnalysisDetail {
  return {
    analysisId: "0d72e663-d572-42ec-a56e-25b2cf366fc7", targetKind: "run_group",
    roundId: null, roundRevision: null, currentRevision: null, stale: false,
    groupId: "fe60e4ee-0000-4000-8000-000000000001", jobIds: [], trialIds: [],
    status: "ready", agent: "codex", error: null, canCancel: false, canDelete: true,
    tokens: null, fileCount: 1, producer: "run-analysis@0.6.0", model: "test/model",
    author: "Dev Contributor", createdAt: "2026-10-19T12:00:00Z", datasetId: null,
    customBenchmarkId: "c01beb85-f6c3-41d8-969c-cd36a344ef8e", configDigest: null,
    roundNumber: null, taskId: null, taskName: null, targetAgent: null, targetModel: null,
    entryFile: "SUMMARY.md", files: [{ path: "SUMMARY.md",
      directory: false, sizeBytes: 10, digest: `sha256:${"a".repeat(64)}`, mode: "0644" }],
    ...overrides,
  };
}

/** Restore real time and API spies after each cache-policy assertion. */
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

/** Ready detail survives queued-history polls but expires after its bounded window. */
it("reuses the pinned ready report during queued-history polls but rechecks after its freshness window", async () => {
  vi.useFakeTimers();
  const report = detail();
  const read = vi.spyOn(api, "fetchAnalysis").mockResolvedValue(report);
  const client = new QueryClient();
  const query = analysisQuery("viewer", report.analysisId);
  await client.fetchQuery(query);
  for (let poll = 0; poll < 3; poll += 1) {
    vi.advanceTimersByTime(5_000);
    expect(await client.fetchQuery(query)).toEqual(report);
  }
  expect(read).toHaveBeenCalledTimes(1);
  vi.advanceTimersByTime(15_000);
  await client.fetchQuery(query);
  expect(read).toHaveBeenCalledTimes(2);
  client.clear();
});

/** Queued detail refreshes immediately and remains isolated by viewer. */
it("refreshes a selected queued detail and never shares it across viewers", async () => {
  const queued = detail({ status: "queued", fileCount: null, files: [] });
  const read = vi.spyOn(api, "fetchAnalysis").mockResolvedValueOnce(queued).mockResolvedValue(detail());
  const client = new QueryClient();
  const query = analysisQuery("viewer", queued.analysisId);
  expect((await client.fetchQuery(query)).status).toBe("queued");
  expect((await client.fetchQuery(query)).status).toBe("ready");
  await client.fetchQuery(analysisQuery("other-viewer", queued.analysisId));
  expect(read).toHaveBeenCalledTimes(3);
  client.clear();
});
