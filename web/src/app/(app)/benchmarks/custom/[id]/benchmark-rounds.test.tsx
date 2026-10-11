import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { BenchmarkRound, RoundColumn } from "@/data/custom-benchmarks-client";
import * as runGroupsApi from "@/data/run-groups-client";

import { BenchmarkRounds } from "./benchmark-rounds";

const JUDGE = { backend: "claude-code", model: "sonnet", effort: "high" };

/** A column for *harness* and *model* under one judge. */
function column(harness: string, model: string, overrides: Partial<RoundColumn> = {}): RoundColumn {
  return {
    configDigest: `sha256:${harness}`,
    harness,
    harnessVersion: "1.0.0",
    modelName: model,
    reasoningEffort: "high",
    judges: [JUDGE],
    meanReward: null,
    scoredTaskCount: 0,
    best: false,
    ...overrides,
  };
}

/** A two-config round over two tasks: codex is best on task a and overall. */
const LATEST: BenchmarkRound = {
  groupId: "g2",
  createdAt: "2026-10-11T10:00:00Z",
  running: false,
  taskCount: 2,
  tasks: [
    { key: "acme/a", taskId: "a2", version: 2, digest: "sha256:a2" },
    { key: "acme/b", taskId: "b1", version: 1, digest: "sha256:b1" },
  ],
  columns: [
    column("codex", "gpt-5.4", { meanReward: 0.75, scoredTaskCount: 2, best: true }),
    column("claude-code", "sonnet", { meanReward: 0.25, scoredTaskCount: 2 }),
  ],
  cells: [
    { taskId: "a2", configDigest: "sha256:codex", meanReward: 1, trialCount: 1, errorCount: 0, best: true },
    { taskId: "a2", configDigest: "sha256:claude-code", meanReward: 0, trialCount: 1, errorCount: 0, best: false },
    { taskId: "b1", configDigest: "sha256:codex", meanReward: 0.5, trialCount: 1, errorCount: 0, best: true },
    { taskId: "b1", configDigest: "sha256:claude-code", meanReward: 0.5, trialCount: 1, errorCount: 0, best: true },
  ],
};

/** The round before: task a at version 1, codex lower. */
const EARLIER: BenchmarkRound = {
  ...LATEST,
  groupId: "g1",
  createdAt: "2026-10-10T10:00:00Z",
  tasks: [
    { key: "acme/a", taskId: "a1", version: 1, digest: "sha256:a1" },
    { key: "acme/b", taskId: "b1", version: 1, digest: "sha256:b1" },
  ],
  columns: [column("codex", "gpt-5.4", { meanReward: 0.5, scoredTaskCount: 2, best: true })],
  cells: [
    { taskId: "a1", configDigest: "sha256:codex", meanReward: 0.5, trialCount: 1, errorCount: 0, best: true },
    { taskId: "b1", configDigest: "sha256:codex", meanReward: 0.5, trialCount: 1, errorCount: 0, best: true },
  ],
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** Renders the rounds of benchmark `bench` for the contributor. */
function renderRounds() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <BenchmarkRounds benchmarkId="bench" devUserId="dev-contributor" />
    </QueryClientProvider>,
  );
}

it("lines each config up per task, marks the best, and shows changes since the round before", async () => {
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([LATEST, EARLIER]);

  renderRounds();

  const table = await screen.findByRole("table", { name: "Round scores" });
  const headings = within(table).getAllByRole("columnheader").map((cell) => cell.textContent);
  expect(headings).toEqual(["Task", "codex · gpt-5.4 · high", "claude-code · sonnet · high"]);
  const rowA = within(table).getByText("acme/a").closest("tr")!;
  expect(rowA).toHaveTextContent("changed from v1");
  expect(within(rowA).getByLabelText("best for this task")).toHaveTextContent("1.00+0.50");
  const means = within(table).getByText("Mean reward").closest("tr")!;
  expect(within(means).getByLabelText("best overall")).toHaveTextContent("0.75+0.25");
  expect(screen.getByText(/best overall/i).closest("p")).toHaveTextContent(
    "codex · gpt-5.4 · high (0.75)",
  );
  expect(screen.getByText(/judged by/)).toHaveTextContent("judged by claude-code · sonnet · high");
});

it("names every judge a column's tasks ran under, the task default among them", async () => {
  const mixed = {
    ...LATEST,
    columns: [
      column("codex", "gpt-5.4", {
        judges: [JUDGE, { backend: "codex", model: "gpt-5.4", effort: "low" }, null],
      }),
    ],
  };
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([mixed]);

  renderRounds();

  expect(await screen.findByText(/judged by/)).toHaveTextContent(
    "judged by claude-code · sonnet · high; codex · gpt-5.4 · low; task default",
  );
});

it("compares with nothing when asked, and lists rounds oldest-numbered", async () => {
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([LATEST, EARLIER]);
  const user = userEvent.setup();
  renderRounds();

  await user.selectOptions(await screen.findByLabelText("Compare with"), "none");

  const table = screen.getByRole("table", { name: "Round scores" });
  expect(table).not.toHaveTextContent("changed from");
  expect(table).not.toHaveTextContent("+0.");
  const options = within(screen.getByLabelText("Round")).getAllByRole("option");
  expect(options.map((option) => option.textContent?.split(" · ")[0])).toEqual([
    "Round 2",
    "Round 1",
  ]);
});

it("runs the shown round again under one key", async () => {
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([LATEST, EARLIER]);
  const rerun = vi
    .spyOn(runGroupsApi, "rerunRunGroup")
    .mockResolvedValue({} as Awaited<ReturnType<typeof runGroupsApi.rerunRunGroup>>);
  const user = userEvent.setup();
  renderRounds();

  await user.click(await screen.findByRole("button", { name: "Run again" }));

  expect(await screen.findByRole("status")).toHaveTextContent("Started a new round");
  expect(rerun).toHaveBeenCalledWith("g2", expect.stringMatching(/^rerun:g2:/));
});

it("retries a failed Run again under its key, and a new round or click gets a new one", async () => {
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([LATEST, EARLIER]);
  const rerun = vi
    .spyOn(runGroupsApi, "rerunRunGroup")
    .mockRejectedValueOnce(new Error("lane busy"))
    .mockRejectedValueOnce(new Error("lane busy"))
    .mockResolvedValue({} as Awaited<ReturnType<typeof runGroupsApi.rerunRunGroup>>);
  const user = userEvent.setup();
  renderRounds();
  const runAgain = await screen.findByRole("button", { name: "Run again" });

  await user.click(runAgain);
  expect(await screen.findByRole("alert")).toHaveTextContent("lane busy");
  await user.click(runAgain);
  await screen.findByRole("alert");
  await user.selectOptions(screen.getByLabelText("Round"), "g1");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Run again" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Started a new round");
  await user.click(screen.getByRole("button", { name: "Run again" }));

  const keys = rerun.mock.calls.map(([groupId, key]) => [groupId, key]);
  expect(keys[0]).toEqual(keys[1]);
  expect(keys[0]![1]).toMatch(/^rerun:g2:/);
  expect(keys[2]![0]).toBe("g1");
  expect(keys[2]![1]).toMatch(/^rerun:g1:/);
  expect(keys[3]![1]).not.toBe(keys[2]![1]);
});

it("never compares a round with itself", async () => {
  const newest: BenchmarkRound = { ...LATEST, groupId: "g3", createdAt: "2026-10-12T10:00:00Z" };
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([
    newest,
    LATEST,
    EARLIER,
  ]);
  const user = userEvent.setup();
  renderRounds();

  await user.selectOptions(await screen.findByLabelText("Compare with"), "g2");
  await user.selectOptions(screen.getByLabelText("Round"), "g2");

  // The comparison moves to the round before the one now shown.
  expect(screen.getByLabelText("Compare with")).toHaveValue("g1");
  expect(screen.getByRole("table", { name: "Round scores" })).toHaveTextContent("changed from v1");
});

it("gives two versions of one task their own rows, named by version", async () => {
  const both: BenchmarkRound = {
    ...LATEST,
    taskCount: 5,
    tasks: [
      { key: "acme/a", taskId: "a1", version: 1, digest: "sha256:a1" },
      { key: "acme/a", taskId: "a2", version: 2, digest: "sha256:a2" },
    ],
    cells: [
      { taskId: "a1", configDigest: "sha256:codex", meanReward: 0.25, trialCount: 1, errorCount: 0, best: true },
      { taskId: "a2", configDigest: "sha256:codex", meanReward: null, trialCount: 0, errorCount: 2, best: false },
    ],
  };
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([both]);

  renderRounds();

  const table = await screen.findByRole("table", { name: "Round scores" });
  const first = within(table).getByText("acme/a@v1").closest("tr")!;
  const second = within(table).getByText("acme/a@v2").closest("tr")!;
  expect(first).toHaveTextContent("0.25");
  expect(second).not.toHaveTextContent("0.25");
  expect(within(second).getByTitle("0 scored trials, 2 scored nothing")).toBeInTheDocument();
  expect(screen.getByText(/Showing the first 2 of 5 tasks/)).toBeInTheDocument();
});

it("says when the benchmark has no rounds yet", async () => {
  vi.spyOn(customBenchmarksApi, "fetchBenchmarkRounds").mockResolvedValue([]);

  renderRounds();

  expect(await screen.findByText(/No runs over this benchmark yet/)).toBeInTheDocument();
});

it("reads the rounds again while one is still running, and stops once it settles", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const unscored = { ...LATEST, running: true, columns: [], cells: [] };
  const fetch = vi
    .spyOn(customBenchmarksApi, "fetchBenchmarkRounds")
    .mockResolvedValueOnce([unscored])
    .mockResolvedValue([LATEST]);
  try {
    renderRounds();
    expect(await screen.findByText(/still running/)).toBeInTheDocument();
    expect(screen.getAllByRole("columnheader")).toHaveLength(1);

    await act(async () => vi.advanceTimersByTimeAsync(5_100));
    await vi.waitFor(() => expect(screen.getAllByRole("columnheader")).toHaveLength(3));
    expect(screen.queryByText(/still running/)).toBeNull();
    await act(async () => vi.advanceTimersByTimeAsync(20_000));

    expect(fetch).toHaveBeenCalledTimes(2);
  } finally {
    vi.useRealTimers();
  }
});
