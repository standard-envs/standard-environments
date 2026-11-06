import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import * as api from "./runs-client";
import { useActiveRuns, useRuns, useTaskRunBatch } from "./runs-hooks";

const VIEWER = "dev-contributor";
const RUNS = `user_runs:${VIEWER}`;
/** A run page holding *items*, as the runs read answers it. */
const page = (items: object[]) => ({ items, total: items.length }) as unknown as api.RunPage;
const moving = { jobId: "job-moving", status: "running" };
const settled = { jobId: "job-settled", status: "succeeded" };

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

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
