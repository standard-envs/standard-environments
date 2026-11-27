import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./runs-client";
import { useActiveRuns, useRuns, useTaskRunBatch } from "./runs-hooks";

/** What a test sets the replica to answer a runs read with; a function answers by the args asked. */
type ReplicaAnswer = unknown;
// The replica delivers nothing unless a test sets its rows, so REST answers as it did.
const replica = vi.hoisted(() => ({
  connected: false,
  mounted: false,
  rows: undefined as { jobId: string; status: string; startedAt?: number | null }[] | undefined,
  list: undefined as ReplicaAnswer,
  listArgs: [] as unknown[],
  active: undefined as ReplicaAnswer,
  activeArgs: [] as unknown[],
  byIds: undefined as ReplicaAnswer,
  byIdsHeld: false,
  byIdsAsked: [] as string[][],
}));
// The fake `runs.byIds` answer last handed out, so an unchanged answer keeps its identity as the replica's does.
const answered = vi.hoisted(() => ({ source: undefined as unknown, key: "", rows: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroConnected: () => replica.connected,
  useZeroReplica: () => replica.mounted,
  useZeroJobs: () => replica.rows,
  // Like the real hooks, a read given no args or no ids answers nothing, and REST answers.
  useZeroRunList: (args: unknown) => {
    replica.listArgs.push(args);
    if (args === undefined) return undefined;
    return typeof replica.list === "function" ? replica.list(args) : replica.list;
  },
  useZeroActiveRuns: (args: unknown) => {
    replica.activeArgs.push(args);
    return args === undefined ? undefined : replica.active;
  },
  useZeroRunsByIds: (jobIds: string[]) => {
    replica.byIdsAsked.push(jobIds);
    // As `runs.byIds` does, the answer holds only rows for the ids asked, and is the same array until either changes.
    const key = jobIds.join(",");
    if (answered.source !== replica.byIds || answered.key !== key) {
      const rows = Array.isArray(replica.byIds) ? replica.byIds.filter((row) => jobIds.includes(row.jobId)) : replica.byIds;
      Object.assign(answered, { source: replica.byIds, key, rows });
    }
    return { rows: jobIds.length === 0 ? undefined : answered.rows, held: replica.byIdsHeld };
  },
}));

const VIEWER = "dev-contributor";
const RUNS = `user_runs:${VIEWER}`;
/** A run page holding *items*, as the runs read answers it. */
const page = (items: object[]) => ({ items, total: items.length }) as unknown as api.RunPage;
const moving = { jobId: "job-moving", status: "running" };
const settled = { jobId: "job-settled", status: "succeeded" };

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => {
  vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks();
  replica.rows = undefined; replica.connected = false; replica.mounted = false; replica.list = undefined; replica.listArgs = [];
  replica.active = undefined; replica.activeArgs = [];
  replica.byIds = undefined; replica.byIdsHeld = false; replica.byIdsAsked = [];
});

/** Let the reads a render started, and the stream it opened, settle. */
const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(1); });
/** A run's id by its number. */
const rowId = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
/** The public run json a stored row holds, as REST serves it. */
const wireRun = (n: number, status = "succeeded", humanPreference: object | null = null) => ({
  job_id: rowId(n), task_id: rowId(1000 + n), task_name: `task-${n}`, task_org: "example", dataset_id: rowId(9000),
  dataset_name: "example/bench", agents: ["codex"], models: ["gpt-5.4"], status, cancel_requested_at: null, best_reward: 1,
  solved: true, cost_usd: 0.1, last_error: null, submitted_at: "2026-08-27T02:15:00Z", started_at: null, finished_at: null,
  submitted_by: "dev-contributor", trial_ids: [], human_preference: humanPreference,
});
/** A `human_preference` as the stored row holds it, with *preferred* votes. */
const wirePreference = (preferred: number) => ({ machine_result_role: "execution_integrity", review_enabled: true, preferred_count: preferred, decided_count: 5, leading: false });
/** The same preference as the page reads it. */
const readPreference = (preferred: number) => ({ role: "execution_integrity", reviewEnabled: true, preferred, decided: 5, leading: false });
/** A stored run row as the replica delivers it, newest first by its number. */
const stored = (n: number, status = "succeeded", humanPreference: object | null = null) => ({ jobId: rowId(n), row: wireRun(n, status, humanPreference), submittedAt: 1_000_000 - n, statusRank: 4, hasReward: true, bestReward: 1 });
/** The cursor a page after `n` starts from. */
const cursorAfter = (n: number) => ({ jobId: rowId(n), submittedAt: 1_000_000 - n, statusRank: 4, hasReward: true, bestReward: 1 });

describe("run lists wait on runs appearing, finishing or going", () => {
  it.each([
    ["a settled page", () => vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled])),
      () => useRuns(VIEWER), [RUNS]],
    ["a page with a run still moving, which keeps its job's subjects", () => vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving])),
      () => useRuns(VIEWER), ["job:job-moving", "job_stage:job-moving", RUNS]],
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

  it("hears a list filtered to an active status on `user:` and on the stored row's write, where a run starting adds a row", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { status: "running" }), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(streamSubjects()).toEqual([`user:${VIEWER}`, RUNS]);

    await act(async () => { emitChange([`user:${VIEWER}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(3);
  });

  it("hears a list sorted by status on `user:` and on the stored row's write, where a run starting on another page moves its rows", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { sort: "status" }), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(streamSubjects()).toEqual([`user:${VIEWER}`, RUNS]);
  });

  it("re-reads a run still moving when its stored row is written, after its job's own write", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });

    await act(async () => { emitChange(["job:job-moving"]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
    await act(async () => { emitChange(["job_stage:job-moving"]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(3);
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
    expect(streamSubjects()).toEqual(["job:job-moving", "job_stage:job-moving", "job_stage:job-queued", RUNS]);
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

describe("a list the replica answers", () => {
  it("makes no page read and opens no stream, and shows a listed run finishing from the next window", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([]));
    replica.connected = true;
    replica.list = [stored(1, "running"), stored(2)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items.map((run) => run.status)).toEqual(["running", "succeeded"]);
    replica.list = [stored(1, "succeeded"), stored(2)];
    view.rerender();
    await settle();
    expect(view.result.current.data?.items.map((run) => run.status)).toEqual(["succeeded", "succeeded"]);
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("waits on a replica that will answer, reading nothing and showing nothing", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.list = ZERO_PENDING;
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toBeUndefined();
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("reads REST and shows its page once a window it showed is revoked", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.list = [stored(1)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(read).not.toHaveBeenCalled();
    replica.list = { zeroReadRevokedAt: 1 };
    view.rerender();
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual(["job-moving"]);
  });

  it("reads REST and shows its page when the window holds a row this bundle cannot parse", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.list = [stored(1), { ...stored(2), row: { job_id: "no" } }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual(["job-moving"]);
  });

  it("answers an empty window as a page with no runs", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    replica.list = [];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { status: "failed" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ items: [], total: 0, offset: 0 });
    expect(read).not.toHaveBeenCalled();
  });

  it("opens the window by the query's own args, with the page's cursor and none of its offset", async () => {
    replica.list = [stored(1)];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { status: "failed", sort: "reward", order: "asc", offset: 50, limit: 50 }, { start: cursorAfter(50) }), { wrapper: Wrapper });
    await settle();
    expect(replica.listArgs.at(-1)).toEqual({ scope: {}, statuses: ["failed"], sort: "reward", order: "asc", start: cursorAfter(50) });
  });

  it.each([
    ["a search", { q: "gpt" }, {}],
    ["a search of another page size", { q: "gpt", limit: 25 }, {}],
  ] as const)("leaves %s to REST", async (_name, query, options) => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled]));
    replica.connected = true;
    replica.list = [stored(1)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, query, options), { wrapper: Wrapper });
    await settle();
    expect(replica.listArgs.every((args) => args === undefined)).toBe(true);
    expect(read).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items[0]).toEqual(settled);
  });

  it.each([
    ["a page size other than 50", { limit: 25 }, {}],
    ["a page past the first with no cursor given", { offset: 50, limit: 50 }, {}],
  ] as const)("asks REST nothing for %s, and says so", async (_name, query, options) => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled]));
    replica.connected = true;
    replica.mounted = true;
    replica.list = [stored(1)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, query, options), { wrapper: Wrapper });
    await settle();
    expect(read).not.toHaveBeenCalled();
    expect(replica.listArgs.every((args) => args === undefined)).toBe(true);
    expect(view.result.current.data).toBeUndefined();
    expect(view.result.current.error).toBeInstanceOf(Error);
    expect(streamSubjects()).toEqual([]);
  });

  it.each([
    ["the list", () => useRuns(VIEWER, { dataset: rowId(1), customBenchmark: rowId(2) }), "fetchRuns"],
    ["the runs in flight", () => useActiveRuns(VIEWER, { dataset: rowId(1), customBenchmark: rowId(2) }), "fetchActiveRuns"],
  ] as const)("refuses both benchmark filters on %s in REST's own words, and asks nothing", async (_name, hook, route) => {
    const read = vi.spyOn(api, route).mockResolvedValue(page([settled]));
    replica.connected = true;
    replica.list = [stored(1)];
    replica.active = [stored(1)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(hook as () => { data?: unknown; error: Error | null }, { wrapper: Wrapper });
    await settle();
    expect(read).not.toHaveBeenCalled();
    expect(view.result.current.data).toBeUndefined();
    expect(view.result.current.error).toMatchObject({ message: "filter by dataset or custom_benchmark, not both", status: 422 });
    expect(replica.listArgs.every((args) => args === undefined)).toBe(true);
    expect(replica.activeArgs.every((args) => args === undefined)).toBe(true);
    expect(streamSubjects()).toEqual([]);
  });

  it("pages REST past the first page REST gave while a mounted replica falls back", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.mounted = true;
    replica.list = [stored(1), { ...stored(2), row: { job_id: "no" } }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { offset: 50, limit: 50 }, { start: null }), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledWith(expect.objectContaining({ offset: 50 }), expect.anything());
    expect(view.result.current.error).toBeNull();
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual(["job-moving"]);
  });

  it.each([
    ["another page size", { limit: 25 }, {}],
    ["a page with no cursor", { offset: 50, limit: 50 }, { start: null }],
  ] as const)("leaves %s to REST where no replica is mounted", async (_name, query, options) => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled]));
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, query, options), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items[0]).toEqual(settled);
  });

  it("reads nothing while disabled", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, {}, { enabled: false }), { wrapper: Wrapper });
    await settle();
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("shows a window with the offset of the rows it holds, until the next window's rows arrive", async () => {
    const first = [stored(1), stored(2)];
    replica.list = first;
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ offset }) => useRuns(VIEWER, { offset, limit: 50 }, { start: offset ? cursorAfter(50) : undefined }), { wrapper: Wrapper, initialProps: { offset: 0 } });
    await settle();
    expect(view.result.current.data).toMatchObject({ offset: 0 });
    // The replica holds the rows it showed while the next window is on its way.
    view.rerender({ offset: 50 });
    expect(view.result.current.data).toMatchObject({ offset: 0, items: [{ jobId: rowId(1) }, { jobId: rowId(2) }] });
    replica.list = [stored(51)];
    view.rerender({ offset: 50 });
    expect(view.result.current.data).toMatchObject({ offset: 50, items: [{ jobId: rowId(51) }] });
  });
});

describe("a window the replica answers states no total", () => {
  /** A window one row longer than a page, which says a next page exists. */
  const longWindow = () => Array.from({ length: 51 }, (_, index) => stored(index + 1));

  it("shows the 50 rows, the 50th row's cursor as next from the 51st row alone, and reads nothing else", async () => {
    const read = vi.spyOn(api, "fetchRuns");
    replica.list = longWindow();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { status: "failed" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items).toHaveLength(50);
    expect(view.result.current.data).toMatchObject({ offset: 0, total: 50, next: cursorAfter(50) });
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("holds no next for a window of 50 rows or fewer", async () => {
    replica.list = Array.from({ length: 50 }, (_, index) => stored(index + 1));
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items).toHaveLength(50);
    expect(view.result.current.data?.next).toBeUndefined();
  });

  it("holds no next while the rows held answered another query at the same offset, until the new query's rows arrive", async () => {
    const held = longWindow();
    replica.list = held;
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ status }) => useRuns(VIEWER, { status }), { wrapper: Wrapper, initialProps: { status: "failed" as "failed" | "succeeded" } });
    await settle();
    expect(view.result.current.data).toMatchObject({ offset: 0, next: cursorAfter(50) });
    // The replica holds the rows it showed while the new query's first window is on its way; their cursor is the old query's.
    view.rerender({ status: "succeeded" });
    expect(view.result.current.data?.items).toHaveLength(50);
    expect(view.result.current.data?.next).toBeUndefined();
    replica.list = longWindow();
    view.rerender({ status: "succeeded" });
    expect(view.result.current.data).toMatchObject({ offset: 0, next: cursorAfter(50) });
  });

  it("states the rows through the last on a window after the first, with or without a 51st row", async () => {
    replica.list = Array.from({ length: 51 }, (_, index) => stored(index + 51));
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ at }) => useRuns(VIEWER, { offset: at, limit: 50 }, { start: cursorAfter(at) }), { wrapper: Wrapper, initialProps: { at: 50 } });
    await settle();
    expect(view.result.current.data).toMatchObject({ offset: 50, total: 100, next: cursorAfter(100) });
    replica.list = [stored(101), stored(102), stored(103)];
    view.rerender({ at: 100 });
    await settle();
    expect(view.result.current.data).toMatchObject({ offset: 100, total: 103 });
    expect(view.result.current.data?.next).toBeUndefined();
  });
});

describe("paging a list by cursors", () => {
  const FIXTURE = Array.from({ length: 120 }, (_, index) => stored(index + 1));
  /** The runs after a cursor, as the replica's window answers them: one array per window, as the real hook holds it. */
  const windows = new Map<string, ReturnType<typeof stored>[]>();
  const windowAfter = ({ start }: { start?: { jobId: string } }) => {
    const from = start ? FIXTURE.findIndex((row) => row.jobId === start.jobId) + 1 : 0;
    const key = String(from);
    if (!windows.has(key)) windows.set(key, FIXTURE.slice(from, from + 51));
    return windows.get(key);
  };

  it("shows the rows the list holds from each offset, by Next and Previous, and asks REST for none", async () => {
    const read = vi.spyOn(api, "fetchRuns");
    const { Wrapper } = liveWrapper();
    const ids = (view: { result: { current: { data?: api.RunPage | null } } }) => view.result.current.data?.items.map((run) => run.jobId);
    // What each offset of the list holds, which a page reached by cursors must show.
    const offsets = [0, 50, 100, 50, 0].map((offset) => FIXTURE.slice(offset, offset + 50).map(({ jobId }) => jobId));

    replica.connected = true;
    replica.list = windowAfter;
    type Stack = readonly NonNullable<NonNullable<api.RunPage["next"]>>[];
    const viaZero = renderHook(({ stack }: { stack: Stack }) => useRuns(VIEWER, { offset: stack.length * 50, limit: 50 }, { start: stack.at(-1) }), { wrapper: Wrapper, initialProps: { stack: [] as Stack } });
    const cursors = [] as (string[] | undefined)[];
    let stack: Stack = [];
    await settle();
    cursors.push(ids(viaZero));
    for (const move of ["next", "next", "previous", "previous"]) {
      if (move === "next") stack = [...stack, viaZero.result.current.data!.next!];
      else stack = stack.slice(0, -1);
      viaZero.rerender({ stack });
      await settle();
      cursors.push(ids(viaZero));
    }
    expect(cursors).toEqual(offsets);
    expect(read).not.toHaveBeenCalled();
    expect(cursors[2]).toHaveLength(20);
    // A cursor is the last row shown, not the extra row that says a next page exists.
    expect(stack).toEqual([]);
    viaZero.rerender({ stack: [cursorAfter(50)] });
    expect(viaZero.result.current.data?.next).toEqual(cursorAfter(100));
  });
});

describe("the active runs the replica answers", () => {
  it("makes no read and opens no stream, and drops a run the next window shows finished", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.active = [stored(1, "running"), stored(2, "pending")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useActiveRuns(VIEWER, { dataset: rowId(9000) }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ total: 2, items: [{ jobId: rowId(1), status: "running" }, { jobId: rowId(2), status: "pending" }] });
    replica.active = [stored(2, "pending")];
    view.rerender();
    await settle();
    expect(view.result.current.data).toMatchObject({ total: 1, items: [{ jobId: rowId(2) }] });
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("reads REST and shows its page when the set holds a row this bundle cannot parse", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.active = [{ ...stored(1, "running"), row: { job_id: "no" } }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useActiveRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual(["job-moving"]);
  });

  it("reads REST and shows its page once a set it showed is revoked", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.connected = true;
    replica.active = [stored(1, "running")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useActiveRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(read).not.toHaveBeenCalled();
    replica.active = { zeroReadRevokedAt: 1 };
    view.rerender();
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual(["job-moving"]);
  });

  it("answers an empty set as a page with no runs, which a new run needs no read to join", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.active = [];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useActiveRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ items: [], total: 0 });
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("waits on a replica that will answer, reading nothing", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.active = ZERO_PENDING;
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useActiveRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toBeUndefined();
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("opens the set by the query's own scope and submitter", async () => {
    replica.active = [stored(1, "running")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useActiveRuns(VIEWER, { dataset: rowId(9000), submittedBy: VIEWER }), { wrapper: Wrapper });
    await settle();
    expect(replica.activeArgs.at(-1)).toEqual({ scope: { datasetId: rowId(9000) }, submittedBy: VIEWER });
  });

  it.each([["a page size", { limit: 5 }], ["an offset", { offset: 5 }]] as const)("asks REST nothing for %s, and says so", async (_name, query) => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.mounted = true;
    replica.active = [stored(1)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useActiveRuns(VIEWER, query), { wrapper: Wrapper });
    await settle();
    expect(read).not.toHaveBeenCalled();
    expect(replica.activeArgs.every((args) => args === undefined)).toBe(true);
    expect(view.result.current.data).toBeUndefined();
    expect(view.result.current.error).toBeInstanceOf(Error);
    expect(streamSubjects()).toEqual([]);
  });

  it("leaves a page size to REST where no replica is mounted", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useActiveRuns(VIEWER, { limit: 5 }), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("leaves a query the replica does not take to REST, with its events", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.active = [stored(1)];
    const { Wrapper } = liveWrapper();
    renderHook(() => useActiveRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(replica.activeArgs.every((args) => args === undefined)).toBe(true);
    expect(read).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(["job:job-moving", "job_stage:job-moving", RUNS]);
  });
});

describe("Retry on a window's rows comes from the row's submitter and the signed-in viewer", () => {
  /** A stored row another account submitted. */
  const byAnother = (n: number) => ({ ...stored(n, "failed"), row: { ...wireRun(n, "failed"), submitted_by: "another-contributor" } });
  const rows = () => [stored(1, "failed"), byAnother(2), { ...stored(3, "failed"), row: { ...wireRun(3, "failed"), submitted_by: null } }];

  it("turns Retry on for the viewer's own run and off for another account's or an unowned one, reading no REST", async () => {
    const read = vi.spyOn(api, "fetchRuns");
    replica.list = rows();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data!.items.map((run) => run.canRetryAgent)).toEqual([true, false, false]);
    expect(read).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("turns Retry off for every row when nobody is signed in", async () => {
    replica.list = rows();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(""), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data!.items.map((run) => run.canRetryAgent)).toEqual([false, false, false]);
  });

  it("follows the viewer, never keeping one account's Retry on another's rows", async () => {
    replica.list = rows();
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ viewer }) => useRuns(viewer), { wrapper: Wrapper, initialProps: { viewer: VIEWER } });
    await settle();
    expect(view.result.current.data!.items[0]!.canRetryAgent).toBe(true);
    view.rerender({ viewer: "another-contributor" });
    expect(view.result.current.data!.items.map((run) => run.canRetryAgent)).toEqual([false, true, false]);
  });

  it("shows the row's own preference, and hands back the same page and rows on a render that changes none of its inputs", async () => {
    replica.list = [stored(1, "failed", wirePreference(4))];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    const before = view.result.current.data!;
    expect(before.items[0]!.humanPreference).toEqual(readPreference(4));
    view.rerender();
    expect(view.result.current.data).toBe(before);
    expect(view.result.current.data!.items).toBe(before.items);
  });

  /** A viewer's preference follows replica updates without another REST request. */
  it("shows a viewer's keyed preference and follows its next vote without a REST read", async () => {
    const read = vi.spyOn(api, "fetchRuns");
    /** A stored run whose authorized part carries the viewer's vote count. */
    const row = (votes: number) => ({ ...stored(1), preferenceParts: [{ preference: { human_preference: wirePreference(votes) } }] });
    replica.list = [row(2)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data!.items[0]!.humanPreference).toEqual(readPreference(2));
    replica.list = [row(3)];
    view.rerender();
    expect(view.result.current.data!.items[0]!.humanPreference).toEqual(readPreference(3));
    expect(read).not.toHaveBeenCalled();
  });
});

describe("a search the replica keeps live", () => {
  const listed = [{ jobId: rowId(1), status: "running", canRetryAgent: false }, { jobId: rowId(2), status: "running" }];

  /** A decision can reach REST's live read before the stored replica catches up. */
  it("keeps the live REST preference while the search replica has the old vote", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ ...listed[0], humanPreference: readPreference(2) }]));
    replica.connected = true;
    replica.byIds = [{ ...stored(1, "running"), preferenceParts: [{ preference: { human_preference: wirePreference(1) } }] }];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data!.items[0]!.humanPreference).toEqual(readPreference(2));
  });

  it("reads its page from REST and lays the replica's rows over it, keeping REST's retry permission and waiting on the viewer's runs alone", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded"), stored(2, "running")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(replica.byIdsAsked.at(-1)).toEqual([rowId(1), rowId(2)]);
    expect(view.result.current.data?.items).toMatchObject([{ jobId: rowId(1), status: "succeeded", canRetryAgent: false }, { jobId: rowId(2), status: "running" }]);
    // The replica's rows carry each run's moves, so no per-job subject stays open.
    expect(streamSubjects()).toEqual([RUNS]);
  });

  it("re-reads its page when the viewer's runs change, so a run that starts or stops matching joins or leaves", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "running"), stored(2, "running")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("re-reads a search filtered to an active status on `user:`, where a listed run finishing leaves its matches", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "running"), stored(2, "running")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt", status: "running" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([`job_stage:${rowId(1)}`, `job_stage:${rowId(2)}`, `user:${VIEWER}`, RUNS]);
    await act(async () => { emitChange([`user:${VIEWER}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps a status-filtered search's moving runs on their stage subjects, so another person's run finishing leaves it", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "running"), stored(2, "running")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt", status: "running" }), { wrapper: Wrapper });
    await settle();
    await act(async () => { emitChange([`job_stage:${rowId(1)}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps a reward-sorted search's moving runs on their stage subjects, so a finished run takes its place in REST's order", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "running"), stored(2, "running")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt", sort: "reward" }), { wrapper: Wrapper });
    await settle();
    await act(async () => { emitChange([`job_stage:${rowId(1)}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps a reward-sorted search's finished runs on their stage subjects, so a regraded reward reorders the page", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ jobId: rowId(1), status: "succeeded" }]));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt", sort: "reward" }), { wrapper: Wrapper });
    await settle();
    await act(async () => { emitChange([`job_stage:${rowId(1)}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("hands back the same page on a render that changes none of its inputs", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    const before = view.result.current.data!;
    view.rerender();
    expect(view.result.current.data).toBe(before);
  });

  it("drops a run the replica delivered and then withdrew, and keeps one REST lists that it never delivered", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([...listed, { jobId: rowId(3), status: "running" }]));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded"), stored(2, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual([rowId(1), rowId(2), rowId(3)]);
    replica.byIds = [stored(1, "succeeded")];
    view.rerender();
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual([rowId(1), rowId(3)]);
  });

  // SEC-1993: another person's run is re-read on no subject the viewer holds, so the replica's complete answer leaving it out re-reads REST once.
  it("re-reads REST once when the replica's complete answer leaves out a run, so a run whose access was revoked leaves the search", async () => {
    const revoked = { jobId: rowId(2), status: "succeeded", submittedBy: "someone-else" };
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValueOnce(page([listed[0], revoked])).mockResolvedValue(page([listed[0]]));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    await settle();
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual([rowId(1)]);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps a run the replica lags behind, re-reading REST once for it and not again while the same runs stay left out", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    await settle();
    await settle();
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual([rowId(1), rowId(2)]);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("does not re-read REST when a re-sorted page leaves out the same runs", async () => {
    const three = [...listed, { jobId: rowId(3), status: "running" as const }];
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValueOnce(page(three)).mockResolvedValue(page([...three].reverse()));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    await settle();
    await settle();
    // The first read, then one re-read for runs 2 and 3; the re-read's page lists them in reverse.
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("re-reads REST for a new search even when it leaves out the same run the last search did", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ q }) => useRuns(VIEWER, { q }), { wrapper: Wrapper, initialProps: { q: "gpt" } });
    await settle();
    await settle();
    expect(read).toHaveBeenCalledTimes(2);
    view.rerender({ q: "gpt-4" });
    await settle();
    await settle();
    await settle();
    // The new search's own read, then its re-read for the run the replica still leaves out.
    expect(read).toHaveBeenCalledTimes(4);
  });

  it("re-reads REST for no rows the replica holds from the page's ids before, only for the new ids' complete answer", async () => {
    const both = [stored(1, "running"), stored(2, "running")];
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValueOnce(page(listed)).mockResolvedValue(page([{ jobId: rowId(3), status: "running" }, ...listed]));
    replica.connected = true;
    replica.byIds = both;
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    replica.byIdsHeld = true;
    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    await settle();
    expect(read).toHaveBeenCalledTimes(2);
    replica.byIdsHeld = false;
    replica.byIds = [stored(3, "running"), ...both];
    view.rerender();
    await settle();
    expect(read).toHaveBeenCalledTimes(2);
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual([rowId(3), rowId(1), rowId(2)]);
  });

  it("re-reads REST when the page's ids change and the new complete answer leaves out a run it delivered before", async () => {
    const third = { jobId: rowId(3), status: "running" };
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValueOnce(page(listed)).mockResolvedValueOnce(page([third, ...listed])).mockResolvedValue(page([third, listed[0]]));
    replica.connected = true;
    replica.byIds = [stored(1, "running"), stored(2, "running")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    replica.byIds = [stored(3, "running"), stored(1, "running")];
    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    await settle();
    expect(read).toHaveBeenCalledTimes(3);
    expect(view.result.current.data?.items.map((run) => run.jobId)).toEqual([rowId(3), rowId(1)]);
  });

  it("takes a withdrawn run off the total with it, so the last page does not offer an empty next page", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([...listed, { jobId: rowId(3), status: "running" }]));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded"), stored(2, "succeeded"), stored(3, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ total: 3 });
    replica.byIds = [stored(1, "succeeded"), stored(2, "succeeded")];
    view.rerender();
    expect(view.result.current.data).toMatchObject({ total: 2 });
    expect(view.result.current.data?.items).toHaveLength(2);
  });

  it("waits on the replica's rows with REST's shown, and on the viewer's runs alone", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = ZERO_PENDING;
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items).toMatchObject(listed);
    expect(streamSubjects()).toEqual([RUNS]);
  });

  it("falls back to REST's own events when the replica will not answer", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual(["job_stage:00000000-0000-4000-8000-000000000001", "job_stage:00000000-0000-4000-8000-000000000002", RUNS]);
  });
});

// A regrade rewrites a finished run's reward, which REST orders by, and emits only that job's stage event; `user_runs:` reaches only the run's owner.
describe("a reward-sorted page REST answers keeps every listed run on its stage subject", () => {
  /** A finished run on the page, by its number. */
  const finished = (n: number) => ({ jobId: rowId(n), status: "succeeded" });
  /** The stage subject a run's regrade is heard on. */
  const stageOf = (n: number) => `job_stage:${rowId(n)}`;

  /** Put the replica in the named state before the hook renders: silent past the deadline, rows still pending, not connected, or its grant revoked. */
  const setReplica = (state: "silent" | "pending" | "offline" | "revoked") => {
    replica.connected = state === "silent" || state === "pending";
    if (state === "pending") replica.byIds = ZERO_PENDING;
    if (state === "revoked") replica.byIds = { zeroReadRevokedAt: 1 };
  };

  // Review note: the `it.each` callbacks carry no docstring, as no `it` or `it.each` callback in this file does; each title says what it does.
  it.each([
    ["a search, the replica connected but silent past the deadline", { q: "gpt", sort: "reward" }, "silent"],
    ["a search, the replica's rows still pending", { q: "gpt", sort: "reward" }, "pending"],
    ["a search, the replica not connected", { q: "gpt", sort: "reward" }, "offline"],
    ["a search, the replica's grant revoked", { q: "gpt", sort: "reward" }, "revoked"],
    ["a list with Only mine cleared", { sort: "reward" }, "offline"],
    ["a list with Only mine cleared, the replica connected but silent", { sort: "reward" }, "silent"],
    ["a list with Only mine checked", { sort: "reward", submittedBy: VIEWER }, "offline"],
  ] as const)("holds a finished run's stage subject on %s, so a regrade re-reads the page", async (_name, query, state) => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([finished(1)]));
    setReplica(state);
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, query), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([stageOf(1), RUNS]);
    await act(async () => { emitChange([stageOf(1)]); await vi.advanceTimersByTimeAsync(1); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["a list", { sort: "reward" }],
    ["a search", { q: "gpt", sort: "reward" }],
  ] as const)("holds one stage subject for each run of a full page on %s, and no more", async (_name, query) => {
    const items = Array.from({ length: api.RUN_PAGE_SIZE }, (_, i) => finished(i + 1));
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page(items));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, query), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([...items.map((_, i) => stageOf(i + 1)), RUNS]);
    expect(streamSubjects()).toHaveLength(api.RUN_PAGE_SIZE + 1);
  });

  // Review note: this checks subjects, not stream instances. `LiveEvents.open()` skips a reopen while the subject union is unchanged, so a reopen needs a changed set,
  // which these reads catch; a mutation churning the query key with the same subjects reopened nothing.
  it("holds the same stage subjects when the replica's rows arrive after the fallback", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([finished(1)]));
    replica.connected = true;
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt", sort: "reward" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([stageOf(1), RUNS]);
    replica.byIds = [stored(1, "succeeded")];
    view.rerender();
    await settle();
    expect(streamSubjects()).toEqual([stageOf(1), RUNS]);
  });

  it.each([
    ["submitted_at", [RUNS]],
    ["status", [`user:${VIEWER}`, RUNS]],
  ] as const)("holds no stage subject for a finished run on a list sorted by %s, which a regrade does not reorder", async (sort, subjects) => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([finished(1)]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { sort }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual(subjects);
  });

  it("keeps a moving run on its own subjects beside a finished run's stage subject on a reward-sorted list", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ jobId: rowId(1), status: "running" }, finished(2)]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { sort: "reward" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([`job:${rowId(1)}`, stageOf(1), stageOf(2), RUNS]);
  });

  it("holds each listed run once on a reward-sorted search with a status filter, the replica answering and no job subject", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ jobId: rowId(1), status: "running" }, finished(2)]));
    replica.connected = true;
    replica.byIds = [stored(1, "running"), stored(2, "succeeded")];
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { q: "gpt", sort: "reward", status: "running" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([stageOf(1), stageOf(2), `user:${VIEWER}`, RUNS]);
  });

  it("drops a run's stage subject when a re-read replaces the page", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page([finished(1)]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { sort: "reward" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([stageOf(1), RUNS]);
    read.mockResolvedValue(page([finished(2)]));
    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    await settle();
    expect(streamSubjects()).toEqual([stageOf(2), RUNS]);
  });
});
