import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import * as api from "./runs-client";
import { useActiveRuns, useRuns, useTaskRunBatch } from "./runs-hooks";

// The replica delivers nothing unless a test sets its rows, so REST answers as it did.
const replica = vi.hoisted(() => ({ connected: false, rows: undefined as { jobId: string; status: string; startedAt?: number | null }[] | undefined }));
vi.mock("@/lib/zero-reads", () => ({ useZeroConnected: () => replica.connected, useZeroJobs: () => replica.rows }));

const VIEWER = "dev-contributor";
const RUNS = `user_runs:${VIEWER}`;
/** A run page holding *items*, as the runs read answers it. */
const page = (items: object[]) => ({ items, total: items.length }) as unknown as api.RunPage;
const moving = { jobId: "job-moving", status: "running" };
const settled = { jobId: "job-settled", status: "succeeded" };

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); replica.rows = undefined; replica.connected = false; });

describe("run lists wait on runs appearing, finishing or going", () => {
  it.each([
    ["a settled page", () => vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled])),
      () => useRuns(VIEWER), [RUNS]],
    ["a page with a run still moving, which keeps its job's subject", () => vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving])),
      () => useRuns(VIEWER), ["job:job-moving", RUNS]],
    ["an empty active list, which a new run interrupts", () => vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([])),
      () => useActiveRuns(VIEWER), [RUNS]],
    ["a task's graded runs", () => vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map() as Awaited<ReturnType<typeof api.fetchTaskRunBatch>>),
      () => useTaskRunBatch(VIEWER, ["task-a"], 10, { live: true }), [RUNS]],
  ] as const)("re-reads %s once per change, and never on a job's other moves", async (_name, spy, hook, subjects) => {
    const read = spy();
    const { Wrapper } = liveWrapper();
    renderHook(hook as () => unknown, { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(subjects);

    await act(async () => { emitChange([`user:${VIEWER}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(1);

    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps a list filtered to an active status on `user:`, where a run starting adds a row", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { status: "running" }), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(streamSubjects()).toEqual([`user:${VIEWER}`]);

    await act(async () => { emitChange([`user:${VIEWER}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps a list sorted by status on `user:`, where a run starting on another page moves its rows", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { sort: "status" }), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(streamSubjects()).toEqual([`user:${VIEWER}`]);
  });
});

describe("a listed run's status comes from the replica once it delivers", () => {
  const queued = { jobId: "job-queued", status: "pending", stage: { phase: "placing" } };

  it("shows a status move with no read, drops the stale stage and waits on stage moves alone", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([queued]));
    replica.connected = true;
    replica.rows = [{ jobId: "job-queued", status: "running" }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items[0]).toMatchObject({ jobId: "job-queued", status: "running", stage: null });
    expect(read).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(["job_stage:job-queued", RUNS]);

    await act(async () => { emitChange(["job_stage:job-queued"]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps the REST row, stage included, while the replica's status matches it", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([queued]));
    replica.rows = [{ jobId: "job-queued", status: "pending" }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items[0]).toEqual(queued);
  });

  it("waits on the stage from the start while the replica is connected, so the stream never reopens when rows land", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([queued]));
    replica.connected = true;
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(streamSubjects()).toEqual(["job_stage:job-queued", RUNS]);
  });

  it("keeps a run the delivered rows leave out on its job subject", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([queued, moving]));
    replica.connected = true;
    replica.rows = [{ jobId: "job-queued", status: "pending" }];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(streamSubjects()).toEqual(["job:job-moving", "job_stage:job-queued", RUNS]);
  });

  it("never moves a settled REST row back to an active status from a replica behind the read", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled]));
    replica.connected = true;
    replica.rows = [{ jobId: "job-settled", status: "running" }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items[0]).toEqual(settled);
    expect(streamSubjects()).toEqual([RUNS]);
  });

  it("shows a started run's start time from the replica, which REST's pending row lacked", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ ...queued, startedAt: null }]));
    replica.connected = true;
    const started = Date.parse("2026-11-06T17:10:00Z");
    replica.rows = [{ jobId: "job-queued", status: "running", startedAt: started }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items[0]).toMatchObject({ status: "running", startedAt: "2026-11-06T17:10:00.000Z" });
  });

  it("keeps a run the replica shows finished on its stage subject until the REST read settles it", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.rows = [{ jobId: "job-moving", status: "succeeded" }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items[0]?.status).toBe("succeeded");
    expect(streamSubjects()).toEqual(["job_stage:job-moving", RUNS]);
  });
});
