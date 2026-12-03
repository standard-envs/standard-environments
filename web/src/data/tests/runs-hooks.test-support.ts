import { act } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";
import { installFakeEventSource } from "@/lib/live-events.test-support";
import type * as api from "../runs-client";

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
const stored = (n: number, status = "succeeded", humanPreference: object | null = null) => ({ jobId: rowId(n), row: wireRun(n, status, humanPreference), submittedAt: 1_000_000 - n, statusRank: 4, hasReward: true, bestReward: 1, graded: true });
/** The cursor a page after `n` starts from. */
const cursorAfter = (n: number) => ({ jobId: rowId(n), submittedAt: 1_000_000 - n, statusRank: 4, hasReward: true, bestReward: 1 });

/** Search rows used by the hook suites. */
const listed = [{ jobId: rowId(1), status: "running", canRetryAgent: false }, { jobId: rowId(2), status: "running" }];

export { cursorAfter, listed, moving, page, readPreference, replica, rowId, RUNS, settle, settled, stored, VIEWER, wirePreference, wireRun };
