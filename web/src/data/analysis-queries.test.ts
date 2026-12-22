import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import * as api from "./analyses-client";
import { DatasetRequestError } from "./dataset-client";
import { analysesQuery, analysisQuery } from "./analysis-queries";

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

/** The full history includes any overlapping job, before exact job and trial matching. */
it("batches concurrent jobs and returns each target's overlapping reports newest first", async () => {
  const client = new QueryClient();
  const a = "fe60e4ee-0000-4000-8000-000000000001";
  const b = "fe60e4ee-0000-4000-8000-000000000002";
  const joint = detail({ targetKind: "jobs", groupId: null, jobIds: [a, b] });
  const second = detail({ targetKind: "jobs", groupId: null, jobIds: [b], analysisId: b });
  const read = vi.spyOn(api, "fetchAnalyses").mockResolvedValue([joint, second]);
  const one = analysesQuery("viewer", { kind: "jobs", jobIds: [a] });
  const two = analysesQuery("viewer", { kind: "jobs", jobIds: [b, a] });
  const histories = await Promise.all([client.fetchQuery(one), client.fetchQuery(two)]);
  expect(read).toHaveBeenCalledTimes(1);
  expect(read).toHaveBeenCalledWith({ kind: "jobs", jobIds: [a, b] }, expect.any(AbortSignal));
  expect(histories).toEqual([[joint], [joint, second]]);
  expect(client.getQueryData(one.queryKey)).toEqual([joint]);
  client.clear();
});

const left = "a206be31-09ec-4c7f-a0ae-f02f04df7d2c";
const right = "b5f258bf-a8fe-4740-b1d2-7a2d4a7ee409";

/** Build separate query keys like the two model rows on SE Analyze. */
function history(id: string, viewer = "viewer") {
  return analysesQuery(viewer, { kind: "jobs", jobIds: [id] });
}

it("separates viewers, query clients, invalid ids and non-job histories", async () => {
  const client = new QueryClient();
  const other = new QueryClient();
  const read = vi.spyOn(api, "fetchAnalyses").mockResolvedValue([]);
  await Promise.all([
    client.fetchQuery(history(left)), client.fetchQuery(history(right, "other")),
    other.fetchQuery(history(right)), client.fetchQuery(history("malformed")),
    client.fetchQuery(analysesQuery("viewer", { kind: "round", roundId: left })),
    client.fetchQuery(analysesQuery("viewer", { kind: "run_group", groupId: right })),
    client.fetchQuery(analysesQuery("viewer", { kind: "jobs", jobIds: [] })),
  ]);
  expect(read).toHaveBeenCalledTimes(7);
  client.clear();
  other.clear();
});

it.each([400, 403, 404, 413, 422])("isolates an individual refusal after a combined %s", async (status) => {
  const client = new QueryClient();
  const refused = new DatasetRequestError("missing", 404);
  const valid = detail({ targetKind: "jobs", groupId: null, jobIds: [left] });
  const read = vi.spyOn(api, "fetchAnalyses")
    .mockRejectedValueOnce(new DatasetRequestError("batch", status))
    .mockImplementation(async (target) => {
      if (target.kind === "jobs" && target.jobIds[0] === left) return [valid];
      throw refused;
    });
  const results = await Promise.allSettled([client.fetchQuery(history(left)), client.fetchQuery(history(right))]);
  expect(results).toEqual([{ status: "fulfilled", value: [valid] }, { status: "rejected", reason: refused }]);
  expect(read).toHaveBeenCalledTimes(3);
  expect(client.getQueryData(history(right).queryKey)).toBeUndefined();
  client.clear();
});

it("does not multiply a server outage into a retry per job", async () => {
  const client = new QueryClient();
  const error = new DatasetRequestError("unavailable", 503);
  const read = vi.spyOn(api, "fetchAnalyses").mockRejectedValue(error);
  const results = await Promise.allSettled([client.fetchQuery(history(left)), client.fetchQuery(history(right))]);
  expect(results).toEqual(Array(2).fill({ status: "rejected", reason: error }));
  expect(read).toHaveBeenCalledTimes(1);
  client.clear();
});

it("drops cancelled rows before dispatch and skips a fully cancelled batch", async () => {
  const client = new QueryClient();
  const read = vi.spyOn(api, "fetchAnalyses").mockResolvedValue([]);
  const first = client.fetchQuery(history(left));
  const second = client.fetchQuery(history(right));
  void client.cancelQueries({ queryKey: history(left).queryKey });
  expect((await Promise.allSettled([first, second])).map((r) => r.status)).toEqual(["rejected", "fulfilled"]);
  expect(read.mock.calls.map(([target]) => target)).toEqual([{ kind: "jobs", jobIds: [right] }]);
  const third = client.fetchQuery(history(left));
  void client.cancelQueries();
  await expect(third).rejects.toBeDefined();
  expect(read).toHaveBeenCalledTimes(1);
  client.clear();
});

it("keeps an in-flight sibling and sends a later refresh to a separate request", async () => {
  const client = new QueryClient();
  const held = Promise.withResolvers<api.Analysis[]>();
  const current = detail({ targetKind: "jobs", groupId: null, jobIds: [left] });
  const read = vi.spyOn(api, "fetchAnalyses").mockReturnValueOnce(held.promise).mockResolvedValue([current]);
  const first = client.fetchQuery(history(left));
  const second = client.fetchQuery(history(right));
  await Promise.resolve();
  await client.cancelQueries({ queryKey: history(left).queryKey });
  await expect(first).rejects.toBeDefined();
  expect(read.mock.calls[0][1]?.aborted).toBe(false);
  expect(await client.fetchQuery(history(left))).toEqual([current]);
  held.resolve([detail({ targetKind: "jobs", groupId: null, jobIds: [left] })]);
  expect(await second).toEqual([]);
  expect(client.getQueryData(history(left).queryKey)).toEqual([current]);
  expect(read).toHaveBeenCalledTimes(2);
  client.clear();
});

it("aborts a shared request when its final reader leaves", async () => {
  const client = new QueryClient();
  const held = Promise.withResolvers<api.Analysis[]>();
  const read = vi.spyOn(api, "fetchAnalyses").mockReturnValue(held.promise);
  const results = Promise.allSettled([client.fetchQuery(history(left)), client.fetchQuery(history(right))]);
  await Promise.resolve();
  await client.cancelQueries();
  expect(read).toHaveBeenCalledTimes(1);
  expect(read.mock.calls[0][1]?.aborted).toBe(true);
  held.resolve([]);
  expect((await results).map((r) => r.status)).toEqual(["rejected", "rejected"]);
  client.clear();
});
