import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useState, type ComponentProps } from "react";
import type { Run } from "@/data/runs-client";
import * as api from "@/data/runs-client";
import { TaskRunExpansion } from "./task-graded-runs";

/** A batch page as the server sends it when it has no totals to report. */
const NO_RUN_TOTALS = { configurations: [], gradeCounts: {}, scoresUpdating: false, scoresStale: false } as const;

/** A persisted completed run with optional overrides. */
function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: "00000001-ccea-4887-b7f7-d8e53cd0d2f3",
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

/** Render one expansion with isolated, retry-free query state. */
function setup(props: Partial<ComponentProps<typeof TaskRunExpansion>> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" devUserId="viewer" {...props} />
  </QueryClientProvider>);
  return { client, ...view };
}

/** Return identifiable rows in a production-shaped page. */
function page(offset: number, count: number, total: number) {
  return { items: Array.from({ length: count }, (_, index) => run({ jobId: `run-${offset + index}`, trialIds: [`trial-${offset + index}`] })),
    offset, limit: 20, ...NO_RUN_TOTALS, hasMore: offset + count < total };
}

afterEach(() => vi.unstubAllGlobals());

it("keeps all ten batch-started runs accessible without paging controls", async () => {
  const first = page(0, 5, 10);
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", page(5, 5, 10)]]));
  setup({ batchResult: { page: { ...first, limit: 5, ...NO_RUN_TOTALS, hasMore: true }, unavailable: false, error: null } });
  const region = await screen.findByRole("region");
  expect(region).toHaveAttribute("tabindex", "0");
  Object.defineProperties(region, {
    scrollHeight: { value: 1000, configurable: true },
    clientHeight: { value: 500, configurable: true },
  });
  fireEvent.scroll(region, { target: { scrollTop: 399 } });
  expect(load).not.toHaveBeenCalled();
  fireEvent.scroll(region, { target: { scrollTop: 100 } });
  expect(load).not.toHaveBeenCalled();
  fireEvent.scroll(region, { target: { scrollTop: 400 } });
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(11));
  expect(load).toHaveBeenCalledWith(["task"], 20, expect.anything(), 5);
  fireEvent.scroll(region);
  expect(load).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("button", { name: /Next|Previous/ })).not.toBeInTheDocument();
});

it("appends beyond twenty rows and retains them when scrolling back up", async () => {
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
  load.mockResolvedValue(new Map([["task", { ...page(20, 1, 21), items: [run({ jobId: "run-19" }), run({ jobId: "run-20" })] }]]));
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

it("refreshes older batch-loaded rows even when the first page is unchanged", async () => {
  const firstPage = { ...page(0, 5, 6), limit: 5, ...NO_RUN_TOTALS, hasMore: true };
  const batch = { page: firstPage, unavailable: false, error: null, updatedAt: 1 };
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", page(5, 1, 6)]]));
  const { client, rerender } = setup({ batchResult: batch });
  const region = await screen.findByRole("region");
  fireEvent.scroll(region);
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(7));
  load.mockResolvedValue(new Map([["task", { ...page(5, 1, 6), items: [run({ jobId: "run-5", model: "Updated model" })] }]]));
  rerender(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="task" devUserId="viewer" batchResult={{ ...batch, updatedAt: 2 }} />
  </QueryClientProvider>);
  expect(await screen.findByText("Updated model")).toBeInTheDocument();
  expect(load).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("region")).toBe(region);
});


it("loads older runs only for the task being scrolled", async () => {
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset) =>
    new Map(taskIds.map((taskId) => [taskId, offset ? page(20, 1, 21) : page(0, 20, 21)])));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <TaskRunExpansion taskId="first" devUserId="viewer" />
    <TaskRunExpansion taskId="second" devUserId="viewer" />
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
      {expanded && <TaskRunExpansion taskId="task" devUserId="viewer" />}</>;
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
  const load = vi.spyOn(api, "fetchTaskRunBatch").mockResolvedValue(new Map([["task", page(5, 20, 30)]]));
  setup({ batchResult: { page: { ...page(0, 5, 30), limit: 5, ...NO_RUN_TOTALS, hasMore: true }, unavailable: false, error: null } });
  await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(26));
  expect(load).toHaveBeenCalledTimes(1);
  expect(load).toHaveBeenCalledWith(["task"], 20, expect.anything(), 5);
});

/** Opening all rounds drains continuation pages without needing more scroll events. */
it("loads all older rounds serially from the trial disclosure", async () => {
  const first = { ...page(0, 1, 41), items: [run({ trialIds: ["a", "b"] })], limit: 1 };
  let finish: ((value: Map<string, ReturnType<typeof page>>) => void) | undefined;
  const load = vi.spyOn(api, "fetchTaskRunBatch")
    .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
    .mockResolvedValueOnce(new Map([["task", page(21, 20, 41)]]));
  setup({ batchResult: { page: first, unavailable: false, error: null } });
  fireEvent.click(await screen.findByRole("button", { name: "2 trials" }));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  expect(load).toHaveBeenLastCalledWith(["task"], 20, expect.anything(), 1);
  await act(async () => finish?.(new Map([["task", page(1, 20, 41)]])));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(load).toHaveBeenLastCalledWith(["task"], 20, expect.anything(), 21);
  await waitFor(() => expect(screen.getAllByRole("link", { name: "View run" })).toHaveLength(40));
});

/** Totals the projector has not stored yet, or failed to, say so above the table. */
it.each([
  [{ scoresUpdating: true, scoresStale: false }, "Scores are still updating."],
  [{ scoresUpdating: true, scoresStale: true }, "Scores may be stale: their last update failed."],
])("labels totals that are not current: %o", async (state, label) => {
  setup({ batchResult: { page: { ...page(0, 1, 1), ...state }, unavailable: false, error: null } });
  expect(await screen.findByText(label)).toHaveAttribute("role", "status");
});
