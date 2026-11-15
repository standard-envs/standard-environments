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
  rows: undefined as { jobId: string; status: string; startedAt?: number | null }[] | undefined,
  list: undefined as ReplicaAnswer,
  listArgs: [] as unknown[],
  active: undefined as ReplicaAnswer,
  activeArgs: [] as unknown[],
  byIds: undefined as ReplicaAnswer,
  byIdsAsked: [] as string[][],
}));
vi.mock("@/lib/zero-reads", () => ({
  useZeroConnected: () => replica.connected,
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
    return jobIds.length === 0 ? undefined : replica.byIds;
  },
}));

const VIEWER = "dev-contributor";
const RUNS = `user_runs:${VIEWER}`;
/** A run page holding *items*, as the runs read answers it. */
const page = (items: object[]) => ({ items, total: items.length }) as unknown as api.RunPage;
const moving = { jobId: "job-moving", status: "running" };
const settled = { jobId: "job-settled", status: "succeeded" };

// The viewer-reads route answers nothing unless a test sets it, as where it is not deployed.
beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); vi.spyOn(api, "fetchViewerReads").mockResolvedValue(undefined); });
afterEach(() => {
  vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks();
  replica.rows = undefined; replica.connected = false; replica.list = undefined; replica.listArgs = [];
  replica.active = undefined; replica.activeArgs = [];
  replica.byIds = undefined; replica.byIdsAsked = [];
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
    ["a page REST reached, which has no cursor", { offset: 50, limit: 50 }, { start: null }],
    ["a page past the first with no cursor given", { offset: 50, limit: 50 }, {}],
    ["a search", { q: "gpt" }, {}],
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

describe("a list's total beside a window the replica answers", () => {
  /** A window one row longer than a page, which says a next page exists. */
  const longWindow = () => Array.from({ length: 51 }, (_, index) => stored(index + 1));

  it("counts apart from the window, keeps its last value across windows, and re-reads it when the viewer's runs change", async () => {
    const count = vi.spyOn(api, "fetchRunCount").mockResolvedValue(480);
    replica.list = longWindow();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { status: "failed" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ total: 480, offset: 0 });
    expect(view.result.current.data?.totalIsLowerBound).toBeUndefined();
    expect(view.result.current.data?.items).toHaveLength(50);
    expect(count).toHaveBeenCalledWith({ status: "failed" }, expect.anything());
    // The count waits on the viewer's runs alone, since the rows wait on nothing.
    expect(streamSubjects()).toEqual([RUNS]);
    await act(async () => { emitChange([RUNS]); await vi.advanceTimersByTimeAsync(1); });
    expect(count).toHaveBeenCalledTimes(2);
  });

  it("counts a list filtered to an active status on `user:`, where a run starting adds a row `user_runs:` leaves out", async () => {
    const count = vi.spyOn(api, "fetchRunCount").mockResolvedValue(480);
    replica.list = longWindow();
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER, { status: "running" }), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([`user:${VIEWER}`]);
    await act(async () => { emitChange([`user:${VIEWER}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(count).toHaveBeenCalledTimes(2);
  });

  it("reads a lower bound until the count answers", async () => {
    vi.spyOn(api, "fetchRunCount").mockReturnValue(new Promise(() => {}));
    replica.list = longWindow();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ total: 51, totalIsLowerBound: true });
  });

  it("knows the total at the last window and asks for no count", async () => {
    const count = vi.spyOn(api, "fetchRunCount").mockResolvedValue(480);
    replica.list = [stored(101), stored(102), stored(103)];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { offset: 100, limit: 50 }, { start: cursorAfter(100) }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data).toMatchObject({ total: 103, offset: 100 });
    expect(view.result.current.data?.totalIsLowerBound).toBeUndefined();
    expect(count).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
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

  it("returns the same rows by Next and Previous as REST returned by offset", async () => {
    vi.spyOn(api, "fetchRunCount").mockResolvedValue(120);
    vi.spyOn(api, "fetchRuns").mockImplementation(async (query) => {
      const offset = query?.offset ?? 0;
      return page(FIXTURE.slice(offset, offset + 50).map(({ jobId }) => ({ jobId, status: "succeeded" })));
    });
    const { Wrapper } = liveWrapper();
    const ids = (view: { result: { current: { data?: api.RunPage | null } } }) => view.result.current.data?.items.map((run) => run.jobId);

    const viaRest = renderHook(({ offset }) => useRuns(VIEWER, { offset, limit: 50 }), { wrapper: Wrapper, initialProps: { offset: 0 } });
    const offsets = [] as (string[] | undefined)[];
    for (const offset of [0, 50, 100, 50, 0]) {
      viaRest.rerender({ offset });
      await settle();
      offsets.push(ids(viaRest));
    }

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

  it("leaves a query the replica does not take to REST, with its events", async () => {
    const read = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(page([moving]));
    replica.active = [stored(1)];
    const { Wrapper } = liveWrapper();
    renderHook(() => useActiveRuns(VIEWER, { limit: 5 }), { wrapper: Wrapper });
    await settle();
    expect(replica.activeArgs.every((args) => args === undefined)).toBe(true);
    expect(read).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(["job:job-moving", RUNS]);
  });
});

describe("what the viewer reads beyond a window's stored rows", () => {
  /** A preference this viewer reads differently from the stored row's. */
  const override = { role: "execution_integrity", reviewEnabled: true, preferred: 9, decided: 12, leading: true } as const;
  const fourRows = () => [stored(1, "failed"), stored(2, "succeeded", wirePreference(1)), stored(3, "succeeded", wirePreference(2)), stored(4, "succeeded", wirePreference(3))];
  const answers = (retry: string[], preferences: [string, typeof override | null][] = []) => ({ retry: new Set(retry), preferences: new Map(preferences) });

  it("asks once for the window's ids and lays the answer over the rows", async () => {
    const reads = vi.spyOn(api, "fetchViewerReads").mockResolvedValue(answers([rowId(1)], [[rowId(2), override], [rowId(3), null]]));
    replica.connected = true;
    replica.list = fourRows();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(reads).toHaveBeenCalledTimes(1);
    expect(reads).toHaveBeenCalledWith([rowId(1), rowId(2), rowId(3), rowId(4)], expect.anything());
    const items = view.result.current.data!.items;
    // Retry is on for the id in the list and off for the ones asked about and left out.
    expect(items.map((run) => run.canRetryAgent)).toEqual([true, false, false, false]);
    expect(items[1]!.humanPreference).toEqual(override);
    expect(items[2]!.humanPreference).toBeNull();
    expect(items[3]!.humanPreference).toEqual(readPreference(3));
  });

  it("asks for the 50 ids shown and not the extra row that says a next page exists", async () => {
    vi.spyOn(api, "fetchRunCount").mockResolvedValue(480);
    const reads = vi.spyOn(api, "fetchViewerReads").mockResolvedValue(answers([]));
    replica.list = Array.from({ length: 51 }, (_, index) => stored(index + 1));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(reads).toHaveBeenCalledTimes(1);
    expect(reads.mock.calls[0]![0]).toHaveLength(50);
    expect(reads.mock.calls[0]![0]).not.toContain(rowId(51));
  });

  it.each([
    ["is still on its way", () => new Promise<never>(() => {})],
    ["is not deployed", () => Promise.resolve(undefined)],
  ] as const)("keeps retry unknown and shows the stored preference while the route %s", async (_name, answer) => {
    vi.spyOn(api, "fetchViewerReads").mockImplementation(answer);
    replica.list = fourRows();
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    const items = view.result.current.data!.items;
    expect(items.map((run) => run.canRetryAgent)).toEqual([undefined, undefined, undefined, undefined]);
    expect(items[1]!.humanPreference).toEqual(readPreference(1));
  });

  it("asks again when the window's ids change, never when a row's status changes", async () => {
    const reads = vi.spyOn(api, "fetchViewerReads").mockResolvedValue(answers([rowId(1)]));
    replica.list = [stored(1, "running")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(reads).toHaveBeenCalledTimes(1);
    view.rerender();
    await settle();
    expect(reads).toHaveBeenCalledTimes(1);

    // Retry does not depend on status, so a run that fails in the window is no new read.
    replica.list = [stored(1, "failed")];
    view.rerender();
    await settle();
    expect(reads).toHaveBeenCalledTimes(1);
    expect(view.result.current.data!.items[0]).toMatchObject({ status: "failed", canRetryAgent: true });

    replica.list = [stored(1, "failed"), stored(2)];
    view.rerender();
    await settle();
    expect(reads).toHaveBeenCalledTimes(2);
    expect(reads.mock.calls[1]![0]).toEqual([rowId(1), rowId(2)]);

    // The same ids in a new window ask nothing.
    replica.list = [stored(1, "succeeded"), stored(2)];
    view.rerender();
    await settle();
    expect(reads).toHaveBeenCalledTimes(2);
  });

  it("claims nothing for an id it did not ask about while the next window's answer loads", async () => {
    vi.spyOn(api, "fetchViewerReads").mockResolvedValueOnce(answers([rowId(1)])).mockReturnValue(new Promise(() => {}));
    replica.list = [stored(1, "failed")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ offset }) => useRuns(VIEWER, { offset, limit: 50 }, { start: offset ? cursorAfter(50) : undefined }), { wrapper: Wrapper, initialProps: { offset: 0 } });
    await settle();
    expect(view.result.current.data!.items[0]!.canRetryAgent).toBe(true);
    replica.list = [stored(51, "failed")];
    view.rerender({ offset: 50 });
    await settle();
    expect(view.result.current.data!.items[0]).toMatchObject({ jobId: rowId(51), canRetryAgent: undefined });
  });

  it("never shows one viewer's answer on another viewer's rows", async () => {
    vi.spyOn(api, "fetchViewerReads").mockResolvedValueOnce(answers([rowId(1)])).mockReturnValue(new Promise(() => {}));
    replica.list = [stored(1, "failed")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ viewer }) => useRuns(viewer), { wrapper: Wrapper, initialProps: { viewer: VIEWER } });
    await settle();
    expect(view.result.current.data!.items[0]!.canRetryAgent).toBe(true);
    view.rerender({ viewer: "another-contributor" });
    await settle();
    expect(view.result.current.data!.items[0]!.canRetryAgent).toBeUndefined();
  });

  it("asks nothing while REST answers the list, as for a visitor or a disconnected replica", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([settled]));
    const { Wrapper } = liveWrapper();
    renderHook(() => useRuns(VIEWER), { wrapper: Wrapper });
    await settle();
    expect(api.fetchViewerReads).not.toHaveBeenCalled();
  });

  it("asks nothing for a search, whose REST page carries REST's retry permission and preference over the replica's rows", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page([{ jobId: rowId(1), status: "running", canRetryAgent: false, humanPreference: readPreference(7) }]));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded", wirePreference(1))];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items[0]).toMatchObject({ jobId: rowId(1), status: "succeeded", canRetryAgent: false, humanPreference: readPreference(7) });
    expect(api.fetchViewerReads).not.toHaveBeenCalled();
  });
});

describe("a search the replica keeps live", () => {
  const listed = [{ jobId: rowId(1), status: "running", canRetryAgent: false }, { jobId: rowId(2), status: "running" }];

  it("reads its page from REST and lays the replica's rows over it, keeping REST's retry permission and waiting on no events", async () => {
    const read = vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = [stored(1, "succeeded")];
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(read).toHaveBeenCalledTimes(1);
    expect(replica.byIdsAsked.at(-1)).toEqual([rowId(1), rowId(2)]);
    expect(view.result.current.data?.items).toMatchObject([{ jobId: rowId(1), status: "succeeded", canRetryAgent: false }, { jobId: rowId(2), status: "running" }]);
    expect(streamSubjects()).toEqual([]);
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

  it("waits on the replica's rows with REST's shown, and on no events", async () => {
    vi.spyOn(api, "fetchRuns").mockResolvedValue(page(listed));
    replica.connected = true;
    replica.byIds = ZERO_PENDING;
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRuns(VIEWER, { q: "gpt" }), { wrapper: Wrapper });
    await settle();
    expect(view.result.current.data?.items).toMatchObject(listed);
    expect(streamSubjects()).toEqual([]);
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
