import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useState, type ComponentProps } from "react";
import * as api from "@/data/runs-client";
import type { Run } from "@/data/runs-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { useZeroRunsByFamily } from "@/lib/zero-reads";
import type { ZeroRunRow } from "@/lib/zero-run-types";
import { TaskRunExpansion, useGradedRunExpansion } from "./task-graded-runs";

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroRunsByFamily: vi.fn(),
}));

const DIGEST = `sha256:${"a".repeat(64)}`;
const TASK_ID = "00000001-ccea-4887-b7f7-d8e53cd0d2f3";
/** Trial ids the wire schema accepts. */
const TRIALS = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"];

/** A batch page as the server sends it when it has no totals to report. */
const NO_RUN_TOTALS = { configurations: [], gradeCounts: {}, scoresUpdating: false, scoresStale: false } as const;

/** A persisted run row as `runs.byFamily` publishes it, with trial outcomes a total folds. */
function zeroRow(n: number, options: {
  version?: number; graded?: boolean; taskId?: string; outcomes?: Record<string, object>;
} = {}): ZeroRunRow {
  const jobId = `3990fc52-2a51-4a02-9a8a-0b4f4f3e2c${String(n).padStart(2, "0")}`;
  return {
    jobId,
    submittedAt: 1_000 - n,
    statusRank: 4,
    hasReward: true,
    bestReward: 1,
    graded: options.graded ?? true,
    row: {
      job_id: jobId,
      task_id: options.taskId ?? TASK_ID,
      task_name: "apex-1",
      task_version: options.version ?? 1,
      task_org: "apex-agents",
      status: "succeeded",
      best_reward: 1,
      cost_usd: 0.1,
      submitted_at: "2026-08-27T02:15:00Z",
      submitted_by: "dev-contributor",
      trial_ids: Object.keys(options.outcomes ?? {}).filter((id) => /^[0-9a-f]{8}-/.test(id)),
      evaluation_configurations: [{
        digest: DIGEST, model_provider: "openai", model_name: "gpt-5.4",
        harness: "codex", harness_version: "1", reasoning_effort: "high", agent_options: {},
        judge: { backend: "openai", model: "gpt-5.4", effort: "high" },
      }],
    },
    outcomeParts: [{ outcomes: options.outcomes ?? {} }],
  };
}

/** One published trial outcome. */
function outcome(solved: boolean) {
  return { configuration: DIGEST, eligible: true, graded: true, solved, reward: solved ? 1 : 0, grades: [] };
}

/** A persisted completed run with optional overrides. */
function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: TASK_ID,
    taskName: "apex-1",
    taskVersion: null,
    org: "apex-agents",
    dataset: "apex-agents/apex-agents",
    agent: "codex",
    model: "gpt-5.4",
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 1,
    costUsd: 0.36,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-08-27T02:15:00Z",
    startedAt: "2026-08-27T02:15:04Z",
    finishedAt: "2026-08-27T02:17:41Z",
    submittedBy: "dev-contributor",
    trialIds: ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f"],
    ...overrides,
  };
}

/** A REST page of runs with generated ids. */
function page(offset: number, count: number, total: number) {
  return {
    items: Array.from({ length: count }, (_, index) => run({
      jobId: `run-${offset + index}`, trialIds: [`trial-${offset + index}`],
    })),
    offset, limit: 20, ...NO_RUN_TOTALS, hasMore: offset + count < total,
  };
}

/** Render one expansion with isolated, retry-free query state; no replica answers unless a test says so. */
function setup(props: Partial<ComponentProps<typeof TaskRunExpansion>> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" {...props} />
  </QueryClientProvider>);
  return { client, ...view };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.mocked(useZeroRunsByFamily).mockReset();
});

it("lists a task family's graded runs, their totals and newest first from Zero without a REST read", async () => {
  const read = vi.spyOn(api, "fetchTaskRunBatch");
  const older = { taskId: "00000002-ccea-4887-b7f7-d8e53cd0d2f3" };
  vi.mocked(useZeroRunsByFamily).mockReturnValue([
    zeroRow(1, { taskId: TASK_ID, version: 2, outcomes: { [TRIALS[0]]: outcome(true), [TRIALS[1]]: outcome(false) } }),
    zeroRow(2, { taskId: older.taskId, version: 1, outcomes: { [TRIALS[2]]: outcome(true) } }),
  ]);
  setup();
  expect(await screen.findByRole("columnheader", { name: "pass@1" })).toBeInTheDocument();
  expect(screen.getByRole("columnheader", { name: "pass@1" })).toHaveAccessibleName("pass@1");
  // Each task version keeps its own total: version 1 is 1 of 2 solved at pass@1, version 2 is 1 of 1.
  expect(screen.getByText("50.00%")).toBeInTheDocument();
  expect(screen.getAllByText("100.00%")).toHaveLength(2);
  // Newest first: the zero row with the later submit time (version 2) leads the table.
  const rows = within(screen.getByRole("table", { name: "Graded runs" })).getAllByRole("row");
  expect(rows[1]).toHaveTextContent("v2");
  expect(rows[2]).toHaveTextContent("v1");
  expect(within(rows[2]).getByRole("link", { name: "View run" })).toHaveAttribute("href", `/trials/${TRIALS[2]}`);
  expect(read).not.toHaveBeenCalled();
});

/** The base row carries a public outcome. A trial submitter can also receive a full keyed outcome. */
function publicRow(n: number, outcomes: Record<string, object>): ZeroRunRow {
  const stored = zeroRow(n, { outcomes });
  return { ...stored, row: { ...stored.row as object, trial_outcomes: outcomes }, outcomeParts: [] };
}

it.each(["Zero", "REST"])("keeps unproven trials individually reachable alongside one counted grade via %s", async (source) => {
  const individual = { ...outcome(true), eligible: false, individual: true };
  const outcomes = { [TRIALS[0]]: individual, [TRIALS[1]]: { ...outcome(false), reward: 0.4 } };
  const mixed = zeroRow(1, { outcomes });
  const single = zeroRow(2, { outcomes: { [TRIALS[2]]: { ...individual, reward: 0.8 } } });
  if (source === "Zero") {
    vi.mocked(useZeroRunsByFamily).mockReturnValue([
      publicRow(1, outcomes), publicRow(2, { [TRIALS[2]]: { ...individual, reward: 0.8 } }),
    ]);
  } else {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ tasks: [{
      task_id: TASK_ID, has_more: false, limit: 20, offset: 0,
      items: [
        { ...mixed.row as object, trial_rewards: { [TRIALS[0]]: 1, [TRIALS[1]]: 0.4 } },
        { ...single.row as object, trial_rewards: { [TRIALS[2]]: 0.8 } },
      ],
      individual_trials: [TRIALS[0], TRIALS[2]],
      split_configurations: { [TRIALS[0]]: DIGEST, [TRIALS[1]]: DIGEST },
      configurations: [{
        task_id: TASK_ID, configuration_digest: DIGEST, trial_count: 1, graded_count: 1,
        success_count: 0, best_reward: 0.4, best_trial_id: TRIALS[1], pass_at_k: { "1": 0 },
      }],
    }] })));
  }
  setup({ taskId: TASK_ID });
  const table = within(await screen.findByRole("table", { name: "Graded runs" }));
  expect(table.getAllByRole("row")).toHaveLength(4);
  expect(table.getAllByText("0.00%")).toHaveLength(1);
  for (const [index, grade] of ["1.00", "0.40", "0.80"].entries()) {
    const row = table.getByText(grade).closest("tr")!;
    expect(within(row).getByRole("link", { name: "View run" })).toHaveAttribute("href", `/trials/${TRIALS[index]}`);
    expect(within(row).queryByText("0.00%") !== null).toBe(index === 1);
  }
});

it("keeps sibling targets off an unresolved trial split from a mixed job", async () => {
  const mixed = publicRow(1, {
    [TRIALS[0]]: { ...outcome(true), eligible: false, individual: true, configuration: null },
    [TRIALS[1]]: { ...outcome(false), reward: 0.4 },
  });
  vi.mocked(useZeroRunsByFamily).mockReturnValue([{ ...mixed, row: {
    ...mixed.row as object, evaluation_configuration_unresolved_count: 1,
    models: ["openai/gpt-5.4"], agents: ["codex"], reasoning_efforts: ["high"],
  } }]);
  setup();
  const table = within(await screen.findByRole("table", { name: "Graded runs" }));
  const unresolved = table.getByText("1.00").closest("tr")!;
  const resolved = table.getByText("0.40").closest("tr")!;
  for (const label of ["gpt-5.4", "codex", "high"]) {
    expect(unresolved).not.toHaveTextContent(label);
    expect(resolved).toHaveTextContent(label);
  }
});

it("does not regroup individual grades when the family has no eligible total", async () => {
  const individual = { ...outcome(true), eligible: false, individual: true };
  vi.mocked(useZeroRunsByFamily).mockReturnValue([
    publicRow(1, { [TRIALS[0]]: individual }),
    publicRow(2, { [TRIALS[1]]: { ...individual, reward: 0.7 } }),
  ]);
  setup();
  const table = within(await screen.findByRole("table", { name: "Graded runs" }));
  expect(table.getAllByRole("row")).toHaveLength(3);
  expect(table.getByText("0.70")).toBeInTheDocument();
  expect(table.queryByText("pass@1")).toBeNull();
});

it("lists a family larger than one REST page without paging it", async () => {
  const read = vi.spyOn(api, "fetchTaskRunBatch");
  /** A distinct trial id for the `n`th family row. */
  const trial = (n: number) => `11111111-1111-4111-8111-${String(n).padStart(12, "0")}`;
  vi.mocked(useZeroRunsByFamily).mockReturnValue(Array.from({ length: 25 }, (_, index) => {
    const n = index + 1;
    return zeroRow(n, { version: n, outcomes: { [trial(n)]: outcome(n % 2 === 0) } });
  }));
  setup();
  await screen.findByRole("table", { name: "Graded runs" });
  expect(screen.getAllByRole("link", { name: "View run" })).toHaveLength(25);
  expect(screen.queryByText("Loading older runs…")).not.toBeInTheDocument();
  expect(read).not.toHaveBeenCalled();
});

it("leaves an ungraded family row out of the list while its outcomes still total", async () => {
  vi.mocked(useZeroRunsByFamily).mockReturnValue([
    zeroRow(1, { graded: true, outcomes: { [TRIALS[0]]: outcome(true) } }),
    zeroRow(2, { graded: false, outcomes: { [TRIALS[1]]: outcome(false) } }),
  ]);
  setup();
  await screen.findByRole("table", { name: "Graded runs" });
  expect(screen.getAllByRole("link", { name: "View run" })).toHaveLength(1);
  // The ungraded row's failed trial still counts against the configuration: one of two solved.
  expect(screen.getByText("50.00%")).toBeInTheDocument();
});

it("says loading while a replica is about to answer, and unavailable once it is revoked", async () => {
  const read = vi.spyOn(api, "fetchTaskRunBatch");
  vi.mocked(useZeroRunsByFamily).mockReturnValue(ZERO_PENDING);
  const { rerender } = setup();
  expect(await screen.findByText("loading…")).toBeInTheDocument();
  vi.mocked(useZeroRunsByFamily).mockReturnValue({ zeroReadRevokedAt: Date.now() });
  rerender(<QueryClientProvider client={new QueryClient()}><TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" /></QueryClientProvider>);
  expect(await screen.findByText("Graded runs unavailable.")).toBeInTheDocument();
  expect(read).not.toHaveBeenCalled();
});

it("re-reads the REST fallback on a run change and while scores are stored", async () => {
  installFakeEventSource();
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", { ...page(0, 1, 1), scoresUpdating: true }]]));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<LiveQueryProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />
  </LiveQueryProvider>);
  await screen.findByRole("table", { name: "Graded runs" });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  markReady();
  // A stored run change re-reads the page, and the page asks for the scores subject while scores are stored.
  await waitFor(() => expect(streamSubjects()).toHaveLength(2));
  expect(streamSubjects()).toEqual(expect.arrayContaining(["user_runs:viewer", "scores"]));
  const before = load.mock.calls.length;
  emitChange(["user_runs:viewer"]);
  await waitFor(() => expect(load.mock.calls.length).toBeGreaterThan(before));
});

it("warns once for a family whose rows it cannot fold, even when it fails again", async () => {
  const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", page(0, 1, 1)]]));
  const bad = [{ ...zeroRow(1), row: { job_id: "not-a-run" } }];
  vi.mocked(useZeroRunsByFamily).mockReturnValue(bad);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />
  </QueryClientProvider>);
  await screen.findByRole("table", { name: "Graded runs" });
  /** The fold-failure warnings this test recorded. */
  const warnings = () => warn.mock.calls.filter(([line]) => String(line).includes("could not be folded"));
  await waitFor(() => expect(warnings()).toHaveLength(1));
  vi.mocked(useZeroRunsByFamily).mockReturnValue([zeroRow(2, { outcomes: { [TRIALS[0]]: outcome(true) } })]);
  view.rerender(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />
  </QueryClientProvider>);
  await screen.findByText("100.00%");
  vi.mocked(useZeroRunsByFamily).mockReturnValue([...bad]);
  view.rerender(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />
  </QueryClientProvider>);
  await waitFor(() => expect(screen.getByRole("table", { name: "Graded runs" })).toBeInTheDocument());
  expect(warnings()).toHaveLength(1);
  warn.mockRestore();
});

it("falls back to REST for a family whose rows this bundle cannot parse", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", page(0, 1, 1)]]));
  vi.mocked(useZeroRunsByFamily).mockReturnValue([{ ...zeroRow(1), row: { job_id: "not-a-run" } }]);
  setup();
  expect(await screen.findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  expect(load).toHaveBeenCalledWith(["task"], 20, expect.anything(), 0);
});

it("keeps one row per job when an offset continuation repeats one", async () => {
  const repeated = run({ jobId: "run-0" });
  vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset
      ? { ...page(1, 1, 2), items: [repeated] }
      : { ...page(0, 1, 2), limit: 1, items: [repeated] }])));
  setup();
  const region = await screen.findByRole("region");
  fireEvent.scroll(region);
  await waitFor(() => expect(api.fetchTaskRunBatch).toHaveBeenCalledTimes(2));
  const table = screen.getByRole("table", { name: "Graded runs" });
  expect(within(table).getAllByRole("row")).toHaveLength(2);
  expect(within(table).queryByText("1 rounds")).not.toBeInTheDocument();
});

it("stops reading REST once a replica answers, dropping its pages and their score banners", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", {
    ...page(0, 1, 2), scoresUpdating: true, hasMore: true,
  }]]));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Rerender the expansion with the same cache while the replica's answer changes. */
  const view = render(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />
  </QueryClientProvider>);
  expect(await screen.findByText("Scores are still updating.")).toBeInTheDocument();
  const region = screen.getByRole("region");
  vi.mocked(useZeroRunsByFamily).mockReturnValue([zeroRow(1, { outcomes: { [TRIALS[0]]: outcome(true) } })]);
  view.rerender(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />
  </QueryClientProvider>);
  expect(await screen.findByText("100.00%")).toBeInTheDocument();
  expect(screen.queryByText("Scores are still updating.")).not.toBeInTheDocument();
  const reads = load.mock.calls.length;
  fireEvent.scroll(region);
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(load).toHaveBeenCalledTimes(reads);
});

it("shows an empty family as no graded runs", async () => {
  vi.mocked(useZeroRunsByFamily).mockReturnValue([]);
  setup();
  expect(await screen.findByText("No graded runs.")).toBeInTheDocument();
});

it("appends beyond twenty REST rows and retains them when scrolling back up", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset ? page(20, 5, 25) : page(0, 20, 25)])));
  setup();
  const region = await screen.findByRole("region");
  fireEvent.scroll(region);
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(26));
  fireEvent.scroll(region, { target: { scrollTop: 0 } });
  expect(load).toHaveBeenCalledTimes(2);
  expect(screen.getAllByRole("link", { name: "View run" })[0]).toHaveAttribute("href", "/trials/trial-0");
});

it("retains rows on continuation failure and retries without duplicates", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValueOnce(new Map([["task", page(0, 20, 21)]])).mockRejectedValueOnce(new Error("Temporary failure"));
  setup();
  const region = await screen.findByRole("region");
  fireEvent.scroll(region);
  expect(await screen.findByRole("alert")).toHaveTextContent("Temporary failure");
  expect(screen.getAllByRole("row")).toHaveLength(21);
  load.mockResolvedValue(new Map([["task", { ...page(20, 2, 21), items: [run({ jobId: "run-19" }), run({ jobId: "run-20" })] }]]));
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(22));
});

it("uses the expansion as the observer root and avoids concurrent loads", async () => {
  let intersect: (() => void) | undefined;
  let root: Element | Document | null | undefined;
  vi.stubGlobal("IntersectionObserver", class {
    /** Capture the observer boundary and emulate its intersection callback. */
    constructor(callback: (entries: { isIntersecting: boolean }[]) => void, options: IntersectionObserverInit) {
      intersect = () => callback([{ isIntersecting: true }]);
      root = options.root;
    }
    /** Observation is driven explicitly by the test. */
    observe() {}
    /** No native observer survives this mock. */
    disconnect() {}
  });
  let resolvePage: ((value: Map<string, ReturnType<typeof page>>) => void) | undefined;
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValueOnce(new Map([["task", page(0, 20, 21)]]))
    .mockImplementationOnce(() => new Promise((resolve) => { resolvePage = resolve; }));
  setup();
  const region = await screen.findByRole("region");
  expect(root).toBe(region);
  act(() => { intersect?.(); intersect?.(); });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  await act(async () => resolvePage?.(new Map([["task", page(20, 1, 21)]])));
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(22));
});

it("refreshes loaded pages without replacing the scroll viewport", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset ? page(20, 1, 21) : page(0, 20, 21)])));
  const { client } = setup();
  const region = await screen.findByRole("region");
  fireEvent.scroll(region);
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(22));
  region.scrollTop = 350;
  await act(async () => { await client.invalidateQueries({ queryKey: ["runs"] }); });
  expect(screen.getByRole("region")).toBe(region);
  expect(region.scrollTop).toBe(350);
  expect(load).toHaveBeenCalledTimes(4);
});

it("loads older runs only for the task being scrolled", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset ? page(20, 1, 21) : page(0, 20, 21)])));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="first" family="apex-agents/first" devUserId="viewer" />
    <TaskRunExpansion taskId="second" family="apex-agents/second" devUserId="viewer" />
  </QueryClientProvider>);
  const first = await screen.findByRole("region", { name: "Graded runs for task first" });
  const second = await screen.findByRole("region", { name: "Graded runs for task second" });
  fireEvent.scroll(first);
  await waitFor(() => expect(within(first).getAllByRole("row")).toHaveLength(22));
  expect(within(second).getAllByRole("row")).toHaveLength(21);
  expect(load).not.toHaveBeenCalledWith(["second"], 20, expect.anything(), 20);
});

it("can collapse and reopen after loading older runs", async () => {
  vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset ? page(20, 1, 21) : page(0, 20, 21)])));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Toggle the expansion without replacing the page's query cache. */
  function Toggle() {
    const [expanded, setExpanded] = useState(true);
    return <><button onClick={() => setExpanded(!expanded)}>Toggle task</button>
      {expanded && <TaskRunExpansion taskId="task" family="apex-agents/apex-1" devUserId="viewer" />}</>;
  }
  render(<QueryClientProvider client={client}><Toggle /></QueryClientProvider>);
  fireEvent.scroll(await screen.findByRole("region"));
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(22));
  fireEvent.click(screen.getByRole("button", { name: "Toggle task" }));
  expect(screen.queryByRole("region")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Toggle task" }));
  expect(await screen.findByRole("region")).toHaveAttribute("tabindex", "0");
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(22));
});

it("fills short viewports without IntersectionObserver before waiting for scrolling", async () => {
  vi.stubGlobal("IntersectionObserver", undefined);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(500);
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.querySelectorAll("tbody tr").length > 5 ? 800 : 400;
  });
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset ? page(5, 20, 30) : { ...page(0, 5, 30), limit: 5 }])));
  setup();
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(26));
  expect(load).toHaveBeenCalledTimes(2);
  expect(load).toHaveBeenLastCalledWith(["task"], 20, expect.anything(), 5);
});

/** Opening all rounds drains continuation pages without needing more scroll events. */
it("loads all older rounds serially from the trial disclosure", async () => {
  const pages = [
    { ...page(0, 1, 3), limit: 1, items: [run({ jobId: "run-0", trialIds: [TRIALS[0], TRIALS[1]] })] },
    { ...page(1, 1, 3), limit: 1 },
    { ...page(2, 1, 3), limit: 1 },
  ];
  // Each page answers a tick later, so the drain sees the next-page state between continuations, as it does live.
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (_taskIds, _limit, _signal, offset) => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    return new Map([["task", pages[offset as number]]]);
  });
  setup();
  fireEvent.click(await screen.findByRole("button", { name: "2 trials" }));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
  for (const call of load.mock.calls) {
    expect(call[0]).toEqual(["task"]);
    expect(call[1]).toBe(20);
  }
  expect(load.mock.calls[1]?.[3]).toBe(1);
  expect(load.mock.calls[2]?.[3]).toBe(2);
  // Both continuations landed: the opened group shows its two trials beside the three runs.
  await waitFor(() => expect(within(screen.getByRole("table", { name: "Graded runs" })).getAllByRole("row")).toHaveLength(6));
});

/** Totals the projector has not stored yet, or failed to, say so above the table. */
it.each([
  [{ scoresUpdating: true, scoresStale: false }, "Scores are still updating."],
  [{ scoresUpdating: true, scoresStale: true }, "Scores may be stale: their last update failed."],
])("labels totals that are not current: %o", async (state, label) => {
  vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", { ...page(0, 1, 1), ...state }]]));
  setup();
  expect(await screen.findByText(label)).toHaveAttribute("role", "status");
});

/** Controllable IntersectionObserver stub that reports visibility only when driven by a test. */
function installControlledObserver() {
  const entries: { target: Element; callback: IntersectionObserverCallback; options?: IntersectionObserverInit; disconnected: boolean }[] = [];
  vi.stubGlobal("IntersectionObserver", class {
    private readonly callback: IntersectionObserverCallback;
    private readonly options?: IntersectionObserverInit;
    private readonly owned: typeof entries = [];
    /** Capture callback and options without firing automatically. */
    constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
      this.callback = callback;
      this.options = options;
    }
    /** Record each observed element so tests can trigger it by task or index. */
    observe(target: Element) {
      const record = { target, callback: this.callback, options: this.options, disconnected: false };
      this.owned.push(record);
      entries.push(record);
    }
    /** Mark every target owned by this observer as disconnected. */
    disconnect() {
      for (const record of this.owned) record.disconnected = true;
    }
  });
  return {
    entries,
    /** Deliver an intersection event for the observed element at *index*. */
    intersect(index: number) {
      const record = entries[index];
      if (!record) throw new Error(`No observed target at index ${index}`);
      act(() => {
        record.callback(
          [{ isIntersecting: true, target: record.target } as IntersectionObserverEntry],
          {} as IntersectionObserver,
        );
      });
    },
  };
}

/** Harness exercising `useGradedRunExpansion` across multiple tasks for demand-loading tests. */
function BulkHarness({ active = true }: { active?: boolean }) {
  const tasks = [
    { id: "task-1", family: "apex-agents/task-1" },
    { id: "task-2", family: "apex-agents/task-2" },
    { id: "task-3", family: "apex-agents/task-3" },
  ];
  const ids = tasks.map((item) => item.id);
  const graded = useGradedRunExpansion("viewer", ids, ids, active);
  return (
    <div>
      <button type="button" onClick={graded.toggleAll}>
        {graded.allExpanded ? "Hide all graded runs" : "Show all graded runs"}
      </button>
      <button type="button">Outside target</button>
      {tasks.map((item) => (
        <div key={item.id} data-testid={`row-${item.id}`}>
          <button type="button" onClick={() => graded.toggleTask(item.id)}>
            Toggle {item.id}
          </button>
          {graded.renderExpansion(item.id, item.family)}
        </div>
      ))}
    </div>
  );
}

it("demand-loads bulk expansions only when intersecting, including late rows", async () => {
  const observer = installControlledObserver();
  const read = vi.spyOn(api, "fetchTaskRunBatch");
  vi.mocked(useZeroRunsByFamily).mockImplementation((family) =>
    family ? [zeroRow(1, { outcomes: { [TRIALS[0]]: outcome(true) } })] : undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  expect(screen.getByRole("button", { name: "Hide all graded runs" })).toBeInTheDocument();
  // Nothing has intersected yet: zero subscriptions and zero REST calls.
  expect(useZeroRunsByFamily).not.toHaveBeenCalled();
  expect(read).not.toHaveBeenCalled();
  expect(observer.entries).toHaveLength(3);

  // First visible row intersects -> only task-1 subscribes and renders.
  observer.intersect(0);
  expect(await within(screen.getByTestId("row-task-1")).findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  expect(useZeroRunsByFamily).toHaveBeenCalledWith("apex-agents/task-1", true);
  expect(useZeroRunsByFamily).not.toHaveBeenCalledWith("apex-agents/task-2", expect.anything());
  expect(useZeroRunsByFamily).not.toHaveBeenCalledWith("apex-agents/task-3", expect.anything());

  // Late row (task-3) intersects while middle row (task-2) was scrolled past -> only task-3 loads.
  observer.intersect(2);
  expect(await within(screen.getByTestId("row-task-3")).findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  expect(useZeroRunsByFamily).toHaveBeenCalledWith("apex-agents/task-3", true);
  expect(useZeroRunsByFamily).not.toHaveBeenCalledWith("apex-agents/task-2", expect.anything());
  expect(read).not.toHaveBeenCalled();
});

it("keeps manual single-task expansion eager even when an observer never intersects", async () => {
  installControlledObserver();
  vi.mocked(useZeroRunsByFamily).mockReturnValue([zeroRow(1, { outcomes: { [TRIALS[0]]: outcome(true) } })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Toggle task-2" }));
  expect(await within(screen.getByTestId("row-task-2")).findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  expect(useZeroRunsByFamily).toHaveBeenCalledWith("apex-agents/task-2", true);

  // Clicking Show all preserves task-2 and defers the newly added tasks until visible.
  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  expect(useZeroRunsByFamily).not.toHaveBeenCalledWith("apex-agents/task-1", expect.anything());
  expect(useZeroRunsByFamily).not.toHaveBeenCalledWith("apex-agents/task-3", expect.anything());
});

it("preserves keyboard focus through actual delayed loading without stealing it back if moved", async () => {
  installControlledObserver();
  let resolveFirst!: (value: Map<string, ReturnType<typeof page>>) => void;
  let resolveSecond!: (value: Map<string, ReturnType<typeof page>>) => void;
  vi.spyOn(api, "fetchTaskRunBatch")
    .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve; }))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));

  // Case 1: focus deferred task-1, stay inside during delayed loading, focus lands on loaded scroll region.
  const deferred1 = screen.getByRole("region", { name: "Graded runs for task task-1" });
  act(() => { deferred1.focus(); });
  expect(await within(screen.getByTestId("row-task-1")).findByText("loading…")).toBeInTheDocument();
  expect(screen.getByTestId("row-task-1").contains(document.activeElement)).toBe(true);
  await act(async () => { resolveFirst(new Map([["task-1", page(0, 1, 1)]])); });
  const loaded1 = await screen.findByRole("region", { name: "Graded runs for task task-1" });
  await waitFor(() => expect(within(loaded1).getByRole("table", { name: "Graded runs" })).toBeInTheDocument());
  expect(loaded1).toHaveFocus();

  // Case 2: focus deferred task-2, move focus elsewhere during delayed loading, focus is NOT stolen back.
  const deferred2 = screen.getByRole("region", { name: "Graded runs for task task-2" });
  const outside = screen.getByRole("button", { name: "Outside target" });
  act(() => { deferred2.focus(); });
  expect(await within(screen.getByTestId("row-task-2")).findByText("loading…")).toBeInTheDocument();
  act(() => { outside.focus(); });
  expect(outside).toHaveFocus();
  await act(async () => { resolveSecond(new Map([["task-2", page(0, 1, 1)]])); });
  const loaded2 = await screen.findByRole("region", { name: "Graded runs for task task-2" });
  await waitFor(() => expect(within(loaded2).getByRole("table", { name: "Graded runs" })).toBeInTheDocument());
  expect(outside).toHaveFocus();
});

it("handles Zero revocation denial on demand-loaded bulk expansions with zero REST reads", async () => {
  const observer = installControlledObserver();
  const read = vi.spyOn(api, "fetchTaskRunBatch");
  vi.mocked(useZeroRunsByFamily).mockReturnValue({ zeroReadRevokedAt: Date.now() });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  expect(useZeroRunsByFamily).not.toHaveBeenCalled();
  observer.intersect(0);
  expect(await within(screen.getByTestId("row-task-1")).findByText("Graded runs unavailable.")).toBeInTheDocument();
  expect(read).not.toHaveBeenCalled();
});

it("loads bulk expansions immediately when IntersectionObserver is unavailable", async () => {
  vi.stubGlobal("IntersectionObserver", undefined);
  vi.mocked(useZeroRunsByFamily).mockReturnValue([zeroRow(1, { outcomes: { [TRIALS[0]]: outcome(true) } })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  await waitFor(() => expect(screen.getAllByRole("table", { name: "Graded runs" })).toHaveLength(3));
  expect(useZeroRunsByFamily).toHaveBeenCalledWith("apex-agents/task-1", true);
  expect(useZeroRunsByFamily).toHaveBeenCalledWith("apex-agents/task-2", true);
  expect(useZeroRunsByFamily).toHaveBeenCalledWith("apex-agents/task-3", true);
});

it("pauses deferred observers while the Tasks tab is hidden and resumes on return", async () => {
  const observer = installControlledObserver();
  vi.mocked(useZeroRunsByFamily).mockReturnValue([zeroRow(1, { outcomes: { [TRIALS[0]]: outcome(true) } })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><BulkHarness active /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  expect(observer.entries).toHaveLength(3);
  view.rerender(<QueryClientProvider client={client}><BulkHarness active={false} /></QueryClientProvider>);
  expect(observer.entries.every((record) => record.disconnected)).toBe(true);

  view.rerender(<QueryClientProvider client={client}><BulkHarness active /></QueryClientProvider>);
  expect(observer.entries).toHaveLength(6);
  observer.intersect(3);
  expect(await within(screen.getByTestId("row-task-1")).findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
});

it("keeps focus restoration when intersection fires in the same batch after onFocus", async () => {
  const observer = installControlledObserver();
  let resolveBatch!: (value: Map<string, ReturnType<typeof page>>) => void;
  vi.spyOn(api, "fetchTaskRunBatch").mockImplementationOnce(
    () => new Promise((resolve) => { resolveBatch = resolve; }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  const deferred1 = screen.getByRole("region", { name: "Graded runs for task task-1" });
  act(() => {
    deferred1.focus();
    observer.entries[0]!.callback(
      [{ isIntersecting: true, target: observer.entries[0]!.target } as IntersectionObserverEntry],
      {} as IntersectionObserver,
    );
  });
  expect(await within(screen.getByTestId("row-task-1")).findByText("loading…")).toBeInTheDocument();
  await act(async () => { resolveBatch(new Map([["task-1", page(0, 1, 1)]])); });
  const loaded1 = await screen.findByRole("region", { name: "Graded runs for task task-1" });
  await waitFor(() => expect(within(loaded1).getByRole("table", { name: "Graded runs" })).toBeInTheDocument());
  expect(loaded1).toHaveFocus();
});

it("keeps manual eager loading free of deferred placeholder height and focus wrappers", async () => {
  vi.mocked(useZeroRunsByFamily).mockReturnValue(ZERO_PENDING);
  setup();
  const loading = await screen.findByText("loading…");
  expect(loading.closest(".min-h-48")).toBeNull();
  expect(loading.closest("[tabindex='-1']")).toBeNull();
});

it("reads no offscreen runs on bulk Show all while keeping manual, intersection and focus eager", async () => {
  const observer = installControlledObserver();
  let resolveFocusRuns!: (value: Map<string, ReturnType<typeof page>>) => void;
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds) => {
    if (taskIds.includes("task-3")) {
      return new Promise((resolve) => { resolveFocusRuns = resolve; });
    }
    return new Map(taskIds.map((id) => [id, page(0, 1, 1)]));
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><BulkHarness /></QueryClientProvider>);

  // Manual toggle loads its runs immediately even when observer has not intersected.
  fireEvent.click(screen.getByRole("button", { name: "Toggle task-2" }));
  await waitFor(() => expect(load).toHaveBeenCalledWith(["task-2"], 20, expect.anything(), 0));
  expect(load).toHaveBeenCalledTimes(1);

  // Bulk Show all reads nothing for offscreen task-1 and task-3.
  fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
  expect(observer.entries).toHaveLength(2);
  expect(load).not.toHaveBeenCalledWith(["task-1"], 20, expect.anything(), 0);
  expect(load).not.toHaveBeenCalledWith(["task-3"], 20, expect.anything(), 0);

  // Intersecting task-1 reads only task-1; task-3 stays unread.
  observer.intersect(0);
  await waitFor(() => expect(load).toHaveBeenCalledWith(["task-1"], 20, expect.anything(), 0));
  expect(load).not.toHaveBeenCalledWith(["task-3"], 20, expect.anything(), 0);

  // Keyboard focus on deferred task-3 reads its runs and preserves focus through delayed load.
  const deferred3 = screen.getByRole("region", { name: "Graded runs for task task-3" });
  act(() => { deferred3.focus(); });
  await waitFor(() => expect(load).toHaveBeenCalledWith(["task-3"], 20, expect.anything(), 0));
  expect(await within(screen.getByTestId("row-task-3")).findByText("loading…")).toBeInTheDocument();
  await act(async () => { resolveFocusRuns(new Map([["task-3", page(0, 1, 1)]])); });
  const loaded3 = await screen.findByRole("region", { name: "Graded runs for task task-3" });
  await waitFor(() => expect(within(loaded3).getByRole("table", { name: "Graded runs" })).toBeInTheDocument());
  expect(loaded3).toHaveFocus();
});
