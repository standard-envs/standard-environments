import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";

import type { BenchmarkHit, TaskHit } from "./search-v2-client";
import { useZeroRankedBenchmarks, useZeroRankedTasks } from "./search-v2-zero";

vi.mock("@/lib/identity", /** Choose the verified viewer for each render. */ async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("@rocicorp/zero", /** Keep the real query builders and feed their listeners directly. */ async (original) => ({
  ...await original<typeof import("@rocicorp/zero")>(),
  ...(await import("@/lib/zero-reads.test-support")).zeroModule,
}));

beforeEach(/** Supply the provider's token exchange. */ () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", /** Mint the test token. */ async () => Response.json({ token: syncJwt("sync") }));
});
afterEach(resetSync);

const a = "abcdef00-0000-4000-8000-000000000001";
const b = "abcdef00-0000-4000-8000-000000000002";
const digest = "sha256:" + "f".repeat(64);
const previous = { source: "blended", model_count: 1, strongest_score: 1, weakest_score: 1, mean_score: 1 } as const;
const metrics = {
  audience: "signed_in", source: "internal_ge", modelCount: 2, strongestScore: 0.5, weakestScore: 0,
  meanScore: 0.25, difficultyBand: "hard", typicalRuntimeSec: 42,
};
const task: TaskHit = {
  task_id: a, digest, reason: { kind: "task" }, score: 7, runtime: { runs: 3, median_seconds: 9 },
  name: "old", title: "Old", apps: ["old"], declared_difficulty: "old", empirical_metrics: previous, mcps: ["source"],
};
const second: TaskHit = { ...task, task_id: b, digest: "sha256:" + "a".repeat(64), score: 8 };
const row = {
  taskId: a, digest, name: "new", title: "New", appSlugs: ["\u0085app", "app ", " ", "other"], difficulty: " easy ",
  metrics: { taskId: a, digest, ...metrics },
};
const other = { ...row, taskId: b, digest: second.digest, name: "other", metrics: undefined };
const benchmark: BenchmarkHit = {
  dataset_id: a, matching_task_count: 2, visible_member_count: 5, reason: { kind: "member" }, empirical_metrics: previous,
};
const publication = {
  datasetId: a, isCurrent: true, name: "org/suite", version: "1", createdAt: 1, sourceRevisionKind: "git",
  sourceRevisionValue: "rev", converterName: "convert", converterVersion: "1", harborVersion: "1",
  sourceUpstream: "https://example.test", sourceDigest: null, sourcePublishedAt: null, licenseExpression: "MIT",
  licenseSource: null, notices: [], signedInScoredRunCount: 3,
  metrics: { datasetId: a, ...metrics, scoredTaskCount: 4, totalTaskCount: 5 },
};

/** Deliver a result from a particular subscription, including retired listeners. */
function deliver(rows: unknown[], state = "complete", index = 0) {
  act(/** Flush the listener update. */ () => sync.listeners[index](rows, state));
}

/** Let the provider finish its token exchange. */
async function mountProvider() {}

it("hydrates exact tasks in ranked order, dropping revoked versions and replacing missing metrics", /** Follow current rows only. */ async () => {
  const { result, rerender } = renderHook(
    /** Keep the ranked viewer fixed as the active account changes. */ (hits: TaskHit[]) => useZeroRankedTasks("alice", hits),
    { wrapper: ZeroReadProvider, initialProps: [second, task] },
  );
  expect(result.current).toEqual({ status: "pending", items: [] });
  await act(mountProvider);
  expect(sync.queries[0]).toHaveProperty("query.queryName", "search.tasks");
  expect(sync.queries).toMatchObject([{ args: { ids: [b, a] } }]);
  deliver([row], "cached");
  deliver([row], "partial");
  expect(result.current).toEqual({ status: "pending", items: [] });
  deliver([row, other]);
  expect(result.current).toEqual({ status: "live", items: [
    { ...second, name: "other", title: "New", apps: ["app", "other"], mcps: [], declared_difficulty: "easy", empirical_metrics: null },
    { ...task, name: "new", title: "New", apps: ["app", "other"], mcps: [], declared_difficulty: "easy", empirical_metrics: {
      source: "internal_ge", model_count: 2, strongest_score: 0.5, weakest_score: 0, mean_score: 0.25,
      difficulty_band: "hard", typical_runtime_sec: 42,
    } },
  ] });
  for (const mismatch of [{ audience: "public" }, { digest: second.digest }, { taskId: b }]) {
    deliver([{ ...row, metrics: { ...row.metrics, ...mismatch } }]);
    expect(result.current.status).toBe("withdrawn");
    expect(result.current.items.map(/** Keep the one remaining version. */ hit => [hit.task_id, hit.empirical_metrics])).toEqual([[a, null]]);
  }
  deliver([{ ...row, digest: second.digest }]);
  expect(result.current).toEqual({ status: "withdrawn", items: [] });
  deliver([row, other]);
  expect(result.current.status).toBe("live");
  rerender([task]);
  expect(result.current).toEqual({ status: "pending", items: [] });
  deliver([row, other]);
  expect(result.current.items).toEqual([]);
  deliver([row], "complete", 1);
  expect(result.current.items).toHaveLength(1);
  sync.userId = "bob";
  rerender([task]);
  expect(result.current).toEqual({ status: "withdrawn", items: [] });
});

it("snapshots named servers for the visible version and clears stale names", /** Follow the live task and its sparse child. */ async () => {
  const { result, rerender } = renderHook(
    /** Stay on one ranked version. */ () => useZeroRankedTasks("alice", [task]),
    { wrapper: ZeroReadProvider },
  );
  await act(mountProvider);
  const mcps = { taskId: a, digest, names: ["mail", "calendar"] };
  deliver([{ ...row, mcps }]);
  mcps.names[0] = "changed";
  mcps.names = ["replacement"];
  rerender();
  expect(result.current).toMatchObject({ status: "live", items: [{ mcps: ["mail", "calendar"] }] });
  for (const child of [{ ...mcps, digest: second.digest }, { ...mcps, taskId: b }, undefined, null]) {
    deliver([{ ...row, mcps: child }]);
    expect(result.current).toMatchObject({ status: "live", items: [{ mcps: [] }] });
  }
  deliver([{ ...row, mcps }]);
  expect(result.current.items[0].mcps).toEqual(["replacement"]);
  act(/** Retire the current view. */ () => connectTo("disconnected"));
  expect(result.current).toEqual({ status: "unavailable", items: [] });
  act(/** Open a fresh listener. */ () => connectTo("connected"));
  deliver([{ ...row, mcps }], "complete", 1);
  expect(result.current.items[0].mcps).toEqual(["replacement"]);
  deliver([], "complete", 1);
  expect(result.current).toEqual({ status: "withdrawn", items: [] });
});

it("keeps benchmark coverage separate from ranked counts and clears withdrawn publications", /** Follow the published scores. */ async () => {
  const { result, rerender } = renderHook(
    /** Ask only for the hits on this page. */ (hits: BenchmarkHit[]) => useZeroRankedBenchmarks("alice", hits),
    { wrapper: ZeroReadProvider, initialProps: [] as BenchmarkHit[] },
  );
  await act(mountProvider);
  expect(result.current).toEqual({ status: "live", items: [] });
  expect(sync.listeners).toHaveLength(0);
  rerender([{ ...benchmark, dataset_id: b }, benchmark]);
  expect(result.current).toEqual({ status: "pending", items: [] });
  expect(sync.queries[0]).toHaveProperty("query.queryName", "search.benchmarks");
  expect(sync.queries).toMatchObject([{ args: { ids: [b, a] } }]);
  const runtime = { ...metrics, modelCount: 0, strongestScore: null, weakestScore: null, meanScore: null, difficultyBand: null };
  const timed = { ...publication, datasetId: b, metrics: { ...runtime, datasetId: b, scoredTaskCount: 0, totalTaskCount: 5 } };
  deliver([publication, timed]);
  expect(result.current.items).toMatchObject([
    { dataset_id: b, empirical_metrics: { model_count: 0, mean_score: null, typical_runtime_sec: 42, scored_task_count: 0 } },
    { ...benchmark, empirical_metrics: { source: "internal_ge", scored_task_count: 4, total_task_count: 5, mean_score: 0.25 } },
  ]);
  for (const mismatch of [{ audience: "public" }, { datasetId: b }]) {
    deliver([{ ...publication, metrics: { ...publication.metrics, ...mismatch } }]);
    expect(result.current).toEqual({ status: "withdrawn", items: [{ ...benchmark, empirical_metrics: null }] });
  }
  deliver([{ ...publication, isCurrent: false }]);
  expect(result.current).toEqual({ status: "withdrawn", items: [] });
  deliver([publication]);
  expect(result.current.items).toHaveLength(1);
  deliver([]);
  expect(result.current).toEqual({ status: "withdrawn", items: [] });
  deliver([publication]);
  act(/** Lose the sync connection. */ () => connectTo("disconnected"));
  expect(result.current).toEqual({ status: "unavailable", items: [] });
  act(/** Open a new sync connection. */ () => connectTo("connected"));
  deliver([publication], "cached", 1);
  expect(result.current.items).toEqual([]);
  deliver([publication, timed], "complete", 1);
  expect(result.current.status).toBe("live");
});
