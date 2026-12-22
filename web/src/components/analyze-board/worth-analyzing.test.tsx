import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { boardSchema, fetchBoardNewTrials, type Board } from "@/data/analyze-board";
import { customBenchmarkSource } from "@/data/run-groups-client";
import { apiUrl } from "@/data/test-support";
import { buildModel, type Model } from "./board-model";
import stored from "./fixtures/stored-board.json";
import { WorthAnalyzing, worthRows } from "./worth-analyzing";

const BENCHMARK = "c01beb85-f6c3-41d8-969c-cd36a344ef8e";
const GROUP = "00000000-0000-0000-0000-000000000000";
const BOARD = { kind: "custom", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
const NEW_TRIALS = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze/new-trials?group_id=${GROUP}`);
const OPTIONS = { plugin: "run-analysis", version: "0.14.0", targets: ["jobs"], refusal: null };
const LAUNCHED = "9dda597c-061c-47e5-8280-c8e062e111c1";
/** The launch reply, as `AnalysisRead` writes a queued run. */
const QUEUED = { analysis_id: LAUNCHED, target_kind: "jobs", status: "queued", producer: "run-analysis@0.14.0", model: null, author: "owner", created_at: "2026-11-01T00:00:00+00:00" };

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** The stored board with a trial list on each run group and these rows on its sections. */
function model(sections: Partial<Pick<Board, "cells" | "task_field" | "outcomes">> = {}): Model {
  const board = boardSchema.parse(stored);
  return buildModel({
    ...board,
    ...sections,
    configurations: board.configurations.map((config, index) => ({ ...config, trial_ids: [`trial-${index}a`, `trial-${index}b`] })),
  });
}

/** An issue on *tasks* in the fields the card reads. */
const issue = (tasks: string[], state = "open") => ({ issueId: tasks.join(), tasks, state }) as never;

/** Mount the card over *serve*, a reply per route. */
function mount(m: Model, serve: (url: string) => unknown) {
  const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(async (input) =>
    new Response(JSON.stringify(serve(String(input))), { status: 200, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  // As `providers.tsx`: a query reads on focus only when it asks to.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } });
  render(<QueryClientProvider client={client}>
    <WorthAnalyzing model={m} board={BOARD} source={customBenchmarkSource(BENCHMARK)} computedAt="2026-11-01T00:00:00+00:00" userId="owner" />
  </QueryClientProvider>);
  return fetchMock;
}

it("lists only run groups holding new trials, the most new first", () => {
  const m = model();
  const [first, second] = m.ids;
  const rows = worthRows(m, new Set(["trial-1a", "trial-1b", "trial-0a"]), []);
  expect(rows.map((row) => [row.id, row.fresh])).toEqual([[second, 2], [first, 1]]);
  expect(worthRows(m, new Set(["trial-1a"]), []).map((row) => row.id)).toEqual([second]);
});

it("names the tasks furthest under the field median, worst first, with their open issues", () => {
  const m = model();
  const id = m.ids[0];
  const tasks = m.tasks.slice(0, 2);
  const shaped = model({
    cells: [
      ...tasks.map((task, index) => ({ config: id, task, key: "reward", mean: 0.1 * index, n: 1, lo: null, hi: null, sd: null })),
      { config: m.ids[1], task: tasks[0], key: "reward", mean: 0.9, n: 1, lo: null, hi: null, sd: null },
    ],
    task_field: tasks.map((task) => ({ key: "reward", task, mean: 0.5, median: 0.5, n: 2, lo: null, hi: null, q1: null, q3: null })),
  });

  const [row] = worthRows(shaped, new Set(["trial-0a"]), [issue([tasks[0]]), issue([tasks[0]], "resolved"), issue(["elsewhere/task"])]);

  expect(row.tasks.map((found) => found.task)).toEqual(tasks);
  expect(row.tasks[0].mean - row.tasks[0].median).toBeCloseTo(-0.5);
  expect(row.tasks[0].issues).toBe(1);
  expect(row.tasks[1].issues).toBe(0);
});

it("leaves out a task at or over the median", () => {
  const m = model();
  const id = m.ids[0], task = m.tasks[0];
  const shaped = model({
    cells: [{ config: id, task, key: "reward", mean: 0.5, n: 1, lo: null, hi: null, sd: null }],
    task_field: [{ key: "reward", task, mean: 0.5, median: 0.5, n: 2, lo: null, hi: null, q1: null, q3: null }],
  });
  expect(worthRows(shaped, new Set(["trial-0a"]), [])[0].tasks).toEqual([]);
});

it("counts each run group's failed trials by who failed", () => {
  const m = model();
  const id = m.ids[0];
  /** One stored outcome row of this run group. */
  const outcome = (fclass: string | null, trials: number, outcome_class = "failed") =>
    ({ config: id, outcome_class, fclass, no_answer: false, refusal: false, trials, tasks: 1 });
  const shaped = model({ outcomes: [outcome("agent", 2), outcome(null, 1), outcome("system", 4), outcome("grader", 5), outcome(null, 9, "scored")] });
  const [row] = worthRows(shaped, new Set(["trial-0a"]), []);
  expect([row.agent, row.grader, row.system]).toEqual([3, 5, 4]);
});

it("shows nothing when every trial has been analyzed", async () => {
  const fetchMock = mount(model(), () => ({ trial_ids: [], launch_job_ids: [], launch_trial_ids: [] }));
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith(NEW_TRIALS, expect.anything()));
  expect(screen.queryByRole("region", { name: "Worth analyzing" })).toBeNull();
  // The issue list is only read for a card that shows.
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("says how much is new and offers to launch exactly the trials the reader may send", async () => {
  const retried = model();
  // An attempt a retry replaced is on the board but never offered, so the total leaves it out.
  const first = retried.cfg[retried.ids[0]];
  first.trial_ids = [...(first.trial_ids ?? []), "trial-0-replaced"];
  first.replaced = ["trial-0-replaced"];
  mount(retried, (url) => url.includes("new-trials")
    ? { trial_ids: ["trial-0a", "trial-1a"], launch_job_ids: ["job-1"], launch_trial_ids: ["trial-1a"] }
    : url.includes("launch-options") ? OPTIONS : []);
  const card = await screen.findByRole("region", { name: "Worth analyzing" });
  expect(card.textContent).toContain("2 of the 4 trials this board counts have no analysis yet");
  expect(await within(card).findByRole("button", { name: "Analyze what is new (1 trial)" })).toBeTruthy();
});

it("launches a jobs analysis of exactly those trials, with no list read naming the jobs", async () => {
  const fetchMock = mount(model(), (url) => url.includes("new-trials")
    ? { trial_ids: ["trial-0a"], launch_job_ids: ["job-1"], launch_trial_ids: ["trial-0a"] }
    : url.includes("launch-options") ? OPTIONS : []);
  fireEvent.click(await screen.findByRole("button", { name: "Analyze what is new (1 trial)" }));
  await vi.waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
  const [, launch] = fetchMock.mock.calls.find(([, init]) => init?.method === "POST")!;
  expect(JSON.parse(String(launch?.body))).toEqual({ job_ids: ["job-1"], trial_ids: ["trial-0a"] });
  expect(fetchMock.mock.calls.some(([input]) => String(input).includes("job_ids="))).toBe(false);
});

it("swaps the launch for a link to it, so a report that files later is not launched again", async () => {
  mount(model(), (url) => url.includes("new-trials")
    ? { trial_ids: ["trial-0a"], launch_job_ids: ["job-1"], launch_trial_ids: ["trial-0a"] }
    : url.includes("launch-options") ? OPTIONS : url.endsWith("/launch") ? QUEUED : []);
  fireEvent.click(await screen.findByRole("button", { name: "Analyze what is new (1 trial)" }));
  const link = await screen.findByRole("link", { name: "Launched analysis" });
  expect(link.getAttribute("href")).toBe(`/benchmarks/analyses/${LAUNCHED}`);
  expect(screen.queryByRole("button", { name: "Analyze what is new (1 trial)" })).toBeNull();
});

it("offers the launch again when the reader comes back, so a failed run can be retried", async () => {
  mount(model(), (url) => url.includes("new-trials")
    ? { trial_ids: ["trial-0a"], launch_job_ids: ["job-1"], launch_trial_ids: ["trial-0a"] }
    : url.includes("launch-options") ? OPTIONS : url.endsWith("/launch") ? QUEUED : []);
  fireEvent.click(await screen.findByRole("button", { name: "Analyze what is new (1 trial)" }));
  await screen.findByRole("link", { name: "Launched analysis" });
  focusManager.setFocused(false);
  focusManager.setFocused(true);
  expect(await screen.findByRole("button", { name: "Analyze what is new (1 trial)" })).toBeTruthy();
  focusManager.setFocused(undefined);
});

it("reads the count again when the reader comes back, since a filed report marks no board", async () => {
  const fetchMock = mount(model(), (url) => url.includes("new-trials")
    ? { trial_ids: ["trial-0a"], launch_job_ids: [], launch_trial_ids: [] }
    : url.includes("launch-options") ? OPTIONS : []);
  await screen.findByRole("region", { name: "Worth analyzing" });
  const reads = () => fetchMock.mock.calls.filter(([input]) => String(input).includes("new-trials")).length;
  expect(reads()).toBe(1);
  focusManager.setFocused(false);
  focusManager.setFocused(true);
  await vi.waitFor(() => expect(reads()).toBe(2));
  focusManager.setFocused(undefined);
});

it("says so when the read fails, so a failure does not read as nothing new", async () => {
  const fetchMock = mount(model(), () => []);
  fetchMock.mockImplementation(async () => new Response("{}", { status: 500 }));
  expect(await screen.findByText("Could not read what is new.")).toBeTruthy();
});

it("reads a public dataset group's new trials from the dataset's own route", async () => {
  const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(async () =>
    new Response(JSON.stringify({ trial_ids: [], launch_job_ids: [], launch_trial_ids: [] }), { status: 200, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  await fetchBoardNewTrials({ kind: "dataset", id: "d1", groupId: GROUP, partitionId: null }, new AbortController().signal);
  expect(String(fetchMock.mock.calls[0][0])).toBe(apiUrl(`/datasets/d1/analyze/new-trials?group_id=${GROUP}`));
});

it("offers no launch when none of the new trials are the reader's to send", async () => {
  mount(model(), (url) => url.includes("new-trials")
    ? { trial_ids: ["trial-0a"], launch_job_ids: [], launch_trial_ids: [] }
    : url.includes("launch-options") ? OPTIONS : []);
  const card = await screen.findByRole("region", { name: "Worth analyzing" });
  expect(card.textContent).toContain("1 of the 4 trials");
  expect(within(card).queryByRole("button")).toBeNull();
});

it("says what a task scored and the field's median, not a bare gap under it", async () => {
  const m = model(), id = m.ids[0], task = m.tasks[0];
  const shaped = model({
    cells: [{ config: id, task, key: "reward", mean: 0, n: 1, lo: null, hi: null, sd: null }],
    task_field: [{ key: "reward", task, mean: 1, median: 1, n: 2, lo: null, hi: null, q1: null, q3: null }],
  });
  mount(shaped, (url) => url.includes("new-trials") ? { trial_ids: ["trial-0a"], launch_job_ids: [], launch_trial_ids: [] } : []);
  const card = await screen.findByRole("region", { name: "Worth analyzing" });
  expect(card.textContent).toContain(`${shaped.taskName(task)} scored 0.00, field median 1.00`);
  expect(card.textContent).not.toContain("under the median");
});

it("prints a score and median that round alike with the decimals that tell them apart", async () => {
  // Production's code-review board lists ge-x543 at 0.51 against a field median of 0.5125 (2026-11-02).
  const m = model(), id = m.ids[0], task = m.tasks[0];
  const shaped = model({
    cells: [{ config: id, task, key: "reward", mean: 0.51, n: 1, lo: null, hi: null, sd: null }],
    task_field: [{ key: "reward", task, mean: 0.5125, median: 0.5125, n: 2, lo: null, hi: null, q1: null, q3: null }],
  });
  mount(shaped, (url) => url.includes("new-trials") ? { trial_ids: ["trial-0a"], launch_job_ids: [], launch_trial_ids: [] } : []);
  const card = await screen.findByRole("region", { name: "Worth analyzing" });
  expect(card.textContent).toContain(`${shaped.taskName(task)} scored 0.510, field median 0.512`);
});
