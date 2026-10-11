import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { CustomBenchmarkMember } from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY, customBenchmark } from "@/data/custom-benchmarks.test-support";
import type { CorpusTask } from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";
import type { BenchmarkSource, RunGroup, RunGroupPage } from "@/data/run-groups-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as identityStore from "@/lib/identity-store";

import { MAX_SUBSET_TASKS } from "../../../runs/benchmark-run-launcher";
import { CustomBenchmarkDetail } from "./custom-benchmark-detail";

const routerPush = vi.hoisted(() => vi.fn());
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: routerReplace }),
}));

/* Both run surfaces have their own suites; here they only echo their props. */
vi.mock("../../../runs/benchmark-run-launcher", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../runs/benchmark-run-launcher")>()),
  /** The launcher, reduced to the source, selection and counts it was handed. */
  BenchmarkRunLauncher: (props: {
    source: BenchmarkSource;
    taskSelection: unknown;
    selectedTaskCount: number;
    totalTaskCount: number;
    resultKey?: string;
    onLaunchingChange?: (launching: boolean) => void;
  }) => (
    <section aria-label="Launch benchmark">
      <output data-testid="result-key">{props.resultKey}</output>
      <button type="button" onClick={() => props.onLaunchingChange?.(true)}>
        Start mocked launch
      </button>
      <button type="button" onClick={() => props.onLaunchingChange?.(false)}>
        Finish mocked launch
      </button>
      <pre data-testid="launch">
        {JSON.stringify({
          source: props.source,
          selection: props.taskSelection,
          count: `${props.selectedTaskCount}/${props.totalTaskCount}`,
        })}
      </pre>
    </section>
  ),
}));
vi.mock("../../../runs/benchmark-runs", () => ({
  /** The runs view, reduced to the source it was handed. */
  BenchmarkRuns: (props: { source: BenchmarkSource }) => (
    <p>runs for {props.source.kind} {props.source.id}</p>
  ),
}));

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";

/** A member row for fork `index`, shaped as the members endpoint returns it. */
function member(index: number): CustomBenchmarkMember {
  const task: CorpusTask = {
    id: `00000000-0000-4000-8000-${index.toString().padStart(12, "0")}`,
    org: "dev-contributor",
    name: `task-${index}-fork`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: null,
    state: "accepted",
    version: 1,
    digest: `sha256:${"a".repeat(64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-09-30T12:00:00Z",
    provenance: "benchmark_reference",
    primaryDomainKey: null,
    primaryCapabilityKey: null,
  };
  return { ordinal: index - 1, runCount: 0, task };
}

/** Renders the detail page on a view, returning its query client. */
function renderDetail(view: "tasks" | "runs" = "tasks") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    client,
    ...render(<CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView={view} />, {
      wrapper: Wrapper,
    }),
  };
}

/** Answers the benchmark and its members reads with these rows. */
function serve(members: readonly CustomBenchmarkMember[], archived = false) {
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({
      taskCount: members.length,
      archivedAt: archived ? "2026-09-30T13:00:00Z" : null,
    }),
  );
  if (!vi.isMockFunction(runGroupsApi.fetchRunGroups)) {
    vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(groupPage([]));
  }
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: members,
    total: members.length,
    limit: 500,
    offset: 0,
  });
}

/** A run group over this benchmark with `active` tasks still queued, as the API returns it. */
function runGroupWith(active: number, groupId = "11111111-0000-4000-8000-0000000000aa"): RunGroup {
  return {
    groupId,
    progress: { queuedCount: active, runningCount: 0 },
  } as unknown as RunGroup;
}

/** One page of run groups. */
function groupPage(items: readonly RunGroup[]): RunGroupPage {
  return { items, total: items.length, limit: 50, offset: 0 };
}

/** The fork names in the member table, top to bottom. */
function rowNames(): string[] {
  const table = screen.getByRole("table", { name: "Benchmark tasks" });
  return within(table)
    .queryAllByRole("link")
    .map((link) => link.textContent?.match(/task-\d+-fork/)?.[0] ?? "");
}

beforeEach(() => {
  // No repository keeps these benchmarks, so the repository panel stays empty.
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  routerReplace.mockReset();
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
});

afterEach(() => {
  vi.restoreAllMocks();
  routerPush.mockReset();
});

it("moves a task down and saves the full order", async () => {
  serve([member(1), member(2), member(3)]);
  const order = vi
    .spyOn(customBenchmarksApi, "setCustomBenchmarkOrder")
    .mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));

  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork", "task-3-fork"]);
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(order).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2).task.id, member(1).task.id, member(3).task.id],
    [member(1).task.id, member(2).task.id, member(3).task.id],
  );
});

it("removes a task only after confirming, then saves without it", async () => {
  serve([member(1), member(2)]);
  const order = vi
    .spyOn(customBenchmarksApi, "setCustomBenchmarkOrder")
    .mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Remove task-1-fork" }));
  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork"]);
  await user.click(screen.getByRole("button", { name: "Remove task-1-fork" }));

  expect(rowNames()).toEqual(["task-2-fork"]);
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(order).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2).task.id],
    [member(1).task.id, member(2).task.id],
  );
});

it("blocks selecting a member the API reports as unrunnable, with its reason", async () => {
  const blocked = member(1);
  serve([
    {
      ...blocked,
      task: {
        ...blocked.task,
        runReadiness: {
          runnable: false,
          admission: "needs_review",
          reason: "Not accepted yet.",
          canTrust: false,
        },
      },
    },
    member(2),
  ]);

  renderDetail();
  const box = await screen.findByRole("checkbox", { name: "Select Task 1" });
  expect(box).toBeDisabled();
  expect(box).toHaveAttribute("title", "Not accepted yet.");
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeEnabled();
  await userEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeChecked();
  expect(box).not.toBeChecked();
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "subset", taskIds: [member(2).task.id] },
    count: "1/2",
  });
});

it("clears the header selection on a second click when a member is not runnable", async () => {
  const blocked = member(1);
  serve([
    {
      ...blocked,
      task: {
        ...blocked.task,
        runReadiness: {
          runnable: false,
          admission: "needs_review",
          reason: "Not accepted yet.",
          canTrust: false,
        },
      },
    },
    member(2),
  ]);
  const user = userEvent.setup();

  renderDetail();
  const header = await screen.findByRole("checkbox", { name: "Select every task" });
  await user.click(header);
  expect(header).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeChecked();
  await user.click(header);
  expect(header).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
});

const blockedReadiness = {
  runnable: false,
  admission: "needs_review",
  reason: "Not accepted yet.",
  canTrust: false,
};

it("disables the header select-all when every member is not runnable", async () => {
  serve([1, 2].map((i) => ({ ...member(i), task: { ...member(i).task, runReadiness: blockedReadiness } })));

  renderDetail();
  expect(await screen.findByRole("checkbox", { name: "Select every task" })).toBeDisabled();
});

it("refuses a header select-all that would exceed the subset cap when a member is blocked", async () => {
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  members[0] = { ...members[0], task: { ...members[0].task, runReadiness: blockedReadiness } };
  serve(members);

  renderDetail();
  const header = await screen.findByRole("checkbox", { name: "Select every task" });
  expect(header).toBeDisabled();
  expect(header).toHaveAttribute("title", expect.stringContaining(`${MAX_SUBSET_TASKS}-task subset limit`));

  await userEvent.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  expect(header).toBeEnabled();
  await userEvent.click(header);
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
  expect(header).toBeDisabled();
});

it("drops a picked member from the launch once a refetch reports it unrunnable", async () => {
  serve([member(1), member(2), member(3)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  serve([{ ...member(1), task: { ...member(1).task, runReadiness: blockedReadiness } }, member(2), member(3)]);
  await act(() => client.invalidateQueries());

  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toEqual({
    source: { kind: "custom", id: BENCHMARK_ID },
    selection: { mode: "subset", taskIds: [member(2).task.id] },
    count: "1/3",
  });
});

it("keeps a launch's result key through a readiness refresh, while a relaunch submits runnable picks", async () => {
  serve([member(1), member(2), member(3)]);
  const user = userEvent.setup();
  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  const launched = JSON.stringify({ mode: "subset", taskIds: [member(1).task.id, member(2).task.id] });
  const selection = () => JSON.parse(screen.getByTestId("launch").textContent ?? "{}").selection;
  const resultKey = () => screen.getByTestId("result-key").textContent;
  expect(resultKey()).toBe(launched);

  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));
  serve([{ ...member(1), task: { ...member(1).task, runReadiness: blockedReadiness } }, member(2), member(3)]);
  await act(() => client.invalidateQueries());
  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Finish mocked launch" }));
  // The result stays under the launched key; the next launch would send only Task 2.
  expect(resultKey()).toBe(launched);
  expect(selection()).toEqual({ mode: "subset", taskIds: [member(2).task.id] });

  await user.click(screen.getByRole("checkbox", { name: "Select Task 3" }));
  const picked = { mode: "subset", taskIds: [member(2).task.id, member(3).task.id] };
  expect(selection()).toEqual(picked);
  expect(resultKey()).toBe(JSON.stringify(picked));
});

it("lets a held launch go once the reader unticks picks that all turned unrunnable", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();
  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launched = JSON.stringify({ mode: "subset", taskIds: [member(1).task.id] });
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));
  serve([{ ...member(1), task: { ...member(1).task, runReadiness: blockedReadiness } }, member(2)]);
  await act(() => client.invalidateQueries());
  await user.click(screen.getByRole("button", { name: "Finish mocked launch" }));
  expect(screen.getByTestId("result-key").textContent).toBe(launched);

  // The live selection was already empty; only the picks move.
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(screen.getByTestId("result-key").textContent).toBe(
    JSON.stringify({ mode: "subset", taskIds: [] }),
  );
  expect(screen.getByRole("region", { name: "Launch benchmark", hidden: true })).not.toBeVisible();
});

it("frees a subset slot when a picked member at the 500-task cap turns unrunnable", async () => {
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  serve(members);
  const user = userEvent.setup();

  const { client } = renderDetail();
  // Every member, then two unticked: a 500-task subset, exactly at the cap.
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  const launch = () => JSON.parse(screen.getByTestId("launch").textContent ?? "{}");
  expect(launch().count).toBe(`${MAX_SUBSET_TASKS}/${MAX_SUBSET_TASKS + 2}`);
  expect(launch().selection.taskIds).toHaveLength(MAX_SUBSET_TASKS);
  expect(screen.getByRole("checkbox", { name: "Select Task 3" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeDisabled();
  serve([
    members[0],
    members[1],
    { ...members[2], task: { ...members[2].task, runReadiness: blockedReadiness } },
    ...members.slice(3),
  ]);
  await act(() => client.invalidateQueries());

  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();
  expect(launch().count).toBe(`${MAX_SUBSET_TASKS - 1}/${MAX_SUBSET_TASKS + 2}`);
  expect(launch().selection.taskIds).not.toContain(members[2].task.id);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeEnabled();
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
  expect(launch().count).toBe(`${MAX_SUBSET_TASKS}/${MAX_SUBSET_TASKS + 2}`);
  expect(launch().selection.taskIds).toContain(members[0].task.id);
}, 60000);

it("launches a custom source over the chosen tasks, and waits on an unsaved order", async () => {
  serve([member(1), member(2), member(3)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 3" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toEqual({
    source: { kind: "custom", id: BENCHMARK_ID },
    selection: { mode: "subset", taskIds: [member(1).task.id, member(3).task.id] },
    count: "2/3",
  });
  await user.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "all" },
    count: "3/3",
  });

  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  expect(screen.getByTestId("launch")).not.toBeVisible();
  expect(screen.getByText("Save or discard the order before launching.")).toBeInTheDocument();
});

it("keeps the configured launcher mounted through an order edit or an empty selection", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");

  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Discard" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(launcher).toBeVisible();
});

// Code review, PR 577: a saved order changed the table key and remounted the
// launcher, dropping the selection and every run setting.
it("keeps the launcher and selection through a saved order", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");
  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  serve([member(2), member(1)]);
  await user.click(screen.getByRole("button", { name: "Save order" }));

  await waitFor(() => expect(screen.queryByRole("button", { name: "Save order" })).toBeNull());
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
});

// Code review, PR 577: a failed member refetch unmounted the table and its launcher
// even though the cached rows were still good.
it("keeps the table and launcher when a member refetch fails, with a Retry", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(
    new Error("Custom benchmark request failed with status 503"),
  );
  await client.invalidateQueries();

  expect(await screen.findByText(/status 503/)).toBeInTheDocument();
  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
});

// Code review, PR 577: a failed benchmark refetch replaced the whole page, taking
// the table and launcher with it, though the cached detail was still good.
it("keeps the page mounted when a benchmark refetch fails, with a Retry", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(
    new Error("Custom benchmark request failed with status 502"),
  );
  await client.invalidateQueries();

  expect(await screen.findByText(/status 502/)).toBeInTheDocument();
  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
});

// Code review, PR 577: a membership refetch re-seeded the table and silently
// dropped an unsaved reorder; Save must then meet the stale check, not dodge it.
it("keeps an unsaved order through a membership change, and saves against what it read", async () => {
  serve([member(1), member(2)]);
  const save = vi
    .spyOn(customBenchmarksApi, "setCustomBenchmarkOrder")
    .mockResolvedValue(undefined);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  serve([member(1), member(2), member(3)]);
  await client.invalidateQueries();

  expect(await screen.findByText(/members changed/i)).toBeInTheDocument();
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(save).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2).task.id, member(1).task.id],
    [member(1).task.id, member(2).task.id],
  );
});

// Code review, PR 577: a failed first read left an error and no way back short of
// a reload; the cached-data branches already offered Retry.
it.each([
  ["benchmark", "fetchCustomBenchmark"],
  ["members", "fetchCustomBenchmarkMembers"],
] as const)("retries a failed first %s read", async (_label, method) => {
  serve([member(1)]);
  const read = vi.spyOn(customBenchmarksApi, method);
  read.mockRejectedValueOnce(new Error("Custom benchmark request failed with status 503"));
  const user = userEvent.setup();

  renderDetail();
  expect(await screen.findByText(/status 503/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Retry" }));

  expect(await screen.findByRole("checkbox", { name: "Select Task 1" })).toBeInTheDocument();
});

// Code review, PR 577: a dirty order survived the membership emptying, so the next
// fork never reseeded the table and "Unsaved order" stuck to ids that were gone.
it("drops a dirty order once every member it held is gone", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  serve([]);
  await client.invalidateQueries();
  expect(await screen.findByText(/No tasks yet/)).toBeInTheDocument();
  serve([member(3)]);
  await client.invalidateQueries();

  await waitFor(() => expect(rowNames()).toEqual(["task-3-fork"]));
  expect(screen.queryByText(/Unsaved order/)).not.toBeInTheDocument();
});

it("rereads the repositories after an archive, so the freed one can hold a new benchmark", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockResolvedValue(undefined as never);
  const user = userEvent.setup();

  const { client } = renderDetail();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  await user.click(await screen.findByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: expect.arrayContaining(["repo-sources"]) }),
    ),
  );
});

// Code review, PR 577: Edit opened the form while an archive was still in flight.
it("holds Edit while an archive is in flight", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
});

// Code review, PR 577: a refused order left the stale members in place, so Discard
// restored them and a retry sent the same stale check.
it("reads the members again when a saved order is refused as stale", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError(
      "the benchmark's members changed since they were read; reload before saving",
      409,
    ),
  );
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  serve([member(1), member(2), member(3)]);
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(await screen.findByText(/members changed since you began/)).toBeInTheDocument();
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  await user.click(screen.getByRole("button", { name: "Discard" }));
  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork", "task-3-fork"]);
});

// Code review, PR 577: the selection stayed editable while a launch was in flight,
// and changing it hid the outcome of runs already created for the old selection.
it("holds the selection and the order while a launch is in flight", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Move task-1-fork down" })).toBeDisabled();
});

// Code review, PR 577: removing every member left an order with no held id, which
// a refetch read as abandoned and replaced with the server's list.
it("keeps an order emptied on purpose when the members are read again", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError(
      "the benchmark's members changed since they were read; reload before saving",
      409,
    ),
  );
  const user = userEvent.setup();

  renderDetail();
  for (const index of [1, 2]) {
    const remove = await screen.findByRole("button", { name: `Remove task-${index}-fork` });
    await user.click(remove);
    await user.click(screen.getByRole("button", { name: `Remove task-${index}-fork` }));
  }
  expect(rowNames()).toEqual([]);
  serve([member(1), member(2), member(3)]);
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(await screen.findByText(/members changed since you began/)).toBeInTheDocument();
  expect(rowNames()).toEqual([]);
});

// Code review, PR 577: the Runs tab unmounted the table, the only copy of an
// unsaved order, so coming back to Tasks lost it.
it("keeps an unsaved order across a visit to Runs", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  await user.click(screen.getByRole("tab", { name: /Tasks/ }));

  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  expect(screen.getByRole("button", { name: "Save order" })).toBeInTheDocument();
});

// Code review, PR 577: an archive in flight held only the header, so an order save
// or a paid launch could still race it from the table below.
it("holds the table and the launcher while an archive is in flight", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(screen.getByRole("button", { name: "Move task-1-fork down" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Start mocked launch" })).toBeDisabled();
});

// Code review, PR 577: every member was rendered at once, and a benchmark forked
// from a large publication holds thousands; rows now render a page at a time.
it("renders the members a page at a time, with the whole order kept", async () => {
  serve(Array.from({ length: 150 }, (_, index) => member(index + 1)));
  const user = userEvent.setup();

  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  await waitFor(() => expect(rowNames()).toHaveLength(100));
  await user.click(screen.getByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("button", { name: "Next page" }));

  expect(rowNames()).toHaveLength(50);
  expect(rowNames()[0]).toBe("task-101-fork");
  expect(screen.getByText("101–150 of 150")).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Select Task 150" })).toBeChecked();
  await user.click(screen.getByRole("button", { name: "Move task-101-fork up" }));
  await user.click(screen.getByRole("button", { name: "Previous page" }));
  expect(rowNames()[99]).toBe("task-101-fork");
});

// Code review, PR 577: an order save and a launch were pending only inside the
// table, so the header still offered Edit and Archive to race them.
it("holds Edit and Archive while an order save is in flight", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Archive…" })).toBeDisabled();
});

it("holds Archive while a launch is in flight", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

  expect(screen.getByRole("button", { name: "Archive…" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
});

// Code review, PR 577: an archived empty benchmark was told to fork into it, which
// the fork dialog and the API both refuse.
it("offers no fork hint on an archived empty benchmark", async () => {
  serve([], true);

  renderDetail();

  expect(await screen.findByText("No tasks.")).toBeInTheDocument();
  expect(screen.queryByText(/Fork tasks from/)).toBeNull();
});

// Code review, PR 577: a members refetch landing mid-save cleared the save's pending
// state, releasing the header and Save order while the PUT was still out.
it("keeps an order save pending across a members refetch", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));
  serve([member(1), member(2), member(3)]);
  await act(() => client.invalidateQueries());
  await waitFor(() => expect(screen.getByText(/members changed since you began/)).toBeInTheDocument());

  expect(screen.getByRole("button", { name: "Edit" })).toBeDisabled();
  expect(screen.getByRole("button", { name: /Sav(e|ing) order|Saving/ })).toBeDisabled();
});

// Code review, PR 577: archiving awaited a refresh that re-read every member page
// (up to 100,000 tasks) before the redirect.
it("archives without reading the members again", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockResolvedValue(
    customBenchmark({ archivedAt: "2026-10-01T12:00:00Z" }),
  );
  const user = userEvent.setup();

  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  const reads = vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
  await user.click(screen.getByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/tasks"));
  expect(vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls).toHaveLength(reads);
});

// Code review, PR 577: archiving over an unsaved order kept the old membership and
// made the benchmark read-only, silently dropping the edit.
it("holds Archive while the order has unsaved edits", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));

  expect(screen.getByRole("button", { name: "Archive…" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Discard" }));
  expect(screen.getByRole("button", { name: "Archive…" })).toBeEnabled();
});

// Code review, PR 577: run counts were read once, and then a 30 s poll reread every
// member page; members are now reread only when one of the benchmark's groups settles.
it("rereads the members when a run group settles, and not on a timer", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi
      .spyOn(runGroupsApi, "fetchRunGroups")
      .mockResolvedValue(groupPage([runGroupWith(1)]));
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const reads = () => vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
    const before = reads();

    groups.mockResolvedValue(groupPage([runGroupWith(0)]));
    await act(() => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(reads()).toBe(before + 1));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(reads()).toBe(before + 1);
  } finally {
    vi.useRealTimers();
  }
});

// Code review, PR 577: settlement was inferred from a group leaving the first page,
// so a group first seen finished, or pushed off by newer ones, was missed or early.
it("rereads the members for a group first seen finished, once", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(groupPage([]));
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const reads = () => vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
    const before = reads();

    groups.mockResolvedValue(groupPage([runGroupWith(0, "finished-fast")]));
    await act(() => vi.advanceTimersByTimeAsync(31_000));
    await waitFor(() => expect(reads()).toBe(before + 1));
    await act(() => vi.advanceTimersByTimeAsync(31_000));
    expect(reads()).toBe(before + 1);
  } finally {
    vi.useRealTimers();
  }
});

it("follows a running group pushed off the first page until it really settles", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi
      .spyOn(runGroupsApi, "fetchRunGroups")
      .mockResolvedValue(groupPage([runGroupWith(1, "long-runner")]));
    const one = vi.spyOn(runGroupsApi, "fetchRunGroup").mockResolvedValue(runGroupWith(1, "long-runner"));
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const reads = () => vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
    const before = reads();

    const newer = Array.from({ length: 50 }, (_, index) => runGroupWith(1, `newer-${index}`));
    groups.mockResolvedValue(groupPage(newer));
    await act(() => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(one).toHaveBeenCalled());
    expect(reads()).toBe(before);

    one.mockResolvedValue(runGroupWith(0, "long-runner"));
    await act(() => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(reads()).toBe(before + 1));
  } finally {
    vi.useRealTimers();
  }
});

// Code review, PR 577: a membership change landing mid-launch rewrote the order and
// selection under the launch, so its outcome was dropped and its lock released.
it("holds a membership change until a pending launch settles", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));
  serve([]);
  await act(() => client.invalidateQueries());
  await waitFor(() =>
    expect(vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length).toBeGreaterThan(1),
  );

  expect(screen.getByRole("table", { name: "Benchmark tasks" })).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Archive…" })).toBeDisabled();
});

it("holds a subset to the 500-task limit the API enforces", async () => {
  const members = Array.from({ length: 502 }, (_, index) => member(index + 1));
  serve(members);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(screen.getByText(/500-task subset limit/)).toBeInTheDocument();
  expect(screen.getByTestId("launch")).not.toBeVisible();
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 3" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    count: "499/502",
  });
  expect(screen.getByTestId("launch")).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Select Task 3" })).toBeEnabled();
});

it("reads no members when it opens on the Runs view", async () => {
  serve([member(1)]);

  renderDetail("runs");

  expect(await screen.findByText(`runs for custom ${BENCHMARK_ID}`)).toBeInTheDocument();
  expect(customBenchmarksApi.fetchCustomBenchmarkMembers).not.toHaveBeenCalled();
});

it("follows a same-page link to the Runs view and a group", async () => {
  serve([member(1)]);

  const { rerender } = renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  rerender(
    <CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="runs" initialGroupId="g1" />,
  );

  expect(await screen.findByText(`runs for custom ${BENCHMARK_ID}`)).toBeInTheDocument();
});

// Code review, PR 577: a tab's own URL update reached the page as new search
// params, and the view-keyed page remounted, dropping the unsaved order anyway.
it("keeps an unsaved order when the tab's URL update comes back as props", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();
  const { rerender } = renderDetail();
  routerReplace.mockImplementation((href: string) => {
    const url = new URL(href, "http://localhost");
    rerender(
      <CustomBenchmarkDetail
        benchmarkId={BENCHMARK_ID}
        initialView={url.searchParams.get("view") === "runs" ? "runs" : "tasks"}
        initialGroupId={url.searchParams.get("group") ?? undefined}
      />,
    );
  });

  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  await user.click(screen.getByRole("tab", { name: /Tasks/ }));

  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
});

it("tells an empty benchmark how to fill it and offers no launch", async () => {
  serve([]);

  renderDetail();

  expect(await screen.findByText(/No tasks yet\. Fork tasks from a/)).toBeInTheDocument();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Launch benchmark" })).not.toBeInTheDocument();
});

it("shows an archived benchmark read-only, with its runs", async () => {
  serve([member(1)], true);
  const user = userEvent.setup();

  renderDetail();

  expect(await screen.findByRole("status")).toHaveTextContent("Archived.");
  await screen.findByRole("table", { name: "Benchmark tasks" });
  for (const name of [/^Edit$/, /^Archive/, /Move/, /Remove/]) {
    expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  }
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  expect(screen.getByText(`runs for custom ${BENCHMARK_ID}`)).toBeInTheDocument();
});

it("archives after confirming and returns to My tasks", async () => {
  serve([member(1)]);
  const archive = vi
    .spyOn(customBenchmarksApi, "archiveCustomBenchmark")
    .mockResolvedValue(customBenchmark({ archivedAt: "2026-09-30T13:00:00Z" }));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(archive).toHaveBeenCalledWith(BENCHMARK_ID);
  expect(routerPush).toHaveBeenCalledWith("/tasks");
});

// Code review, PR 577: an archive that finished after the reader left still pulled
// them back to My tasks.
it("drops the archive redirect once the page unmounts", async () => {
  serve([member(1)]);
  let finish: (benchmark: ReturnType<typeof customBenchmark>) => void = () => undefined;
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));
  cleanup();
  finish(customBenchmark({ archivedAt: "2026-09-30T13:00:00Z" }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  expect(routerPush).not.toHaveBeenCalled();
});

// Code review, PR 577: Keep hid the confirmation while the archive went on.
it("holds Keep while an archive is in flight", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Archive…" }));
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(screen.getByRole("button", { name: "Keep" })).toBeDisabled();
});

// Code review, PR 577: an edit made while the save was in flight was lost on refetch.
it("locks move and remove while the order is saving", async () => {
  serve([member(1), member(2), member(3)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));

  for (const name of [/^Move task-/, /^Remove task-/]) {
    for (const control of screen.getAllByRole("button", { name })) {
      expect(control).toBeDisabled();
    }
  }
});

it("edits the fields with the shared form", async () => {
  serve([member(1)]);
  const update = vi
    .spyOn(customBenchmarksApi, "updateCustomBenchmark")
    .mockResolvedValue(customBenchmark({ name: "Renamed" }));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Edit" }));
  const form = screen.getByRole("region", { name: "Edit benchmark" });
  const name = within(form).getByRole("textbox", { name: "name" });
  await user.clear(name);
  await user.type(name, "Renamed");
  await within(form).findByRole("list", { name: "Domain selections" });
  await user.click(within(form).getByRole("button", { name: "Save" }));

  expect(update).toHaveBeenCalledWith(
    BENCHMARK_ID,
    expect.objectContaining({ name: "Renamed", domainKeys: ["software_computing"] }),
  );
});

it("says so when the benchmark is not the caller's", async () => {
  const missing = new customBenchmarksApi.CustomBenchmarkRequestError(
    `no custom benchmark ${BENCHMARK_ID}`,
    404,
  );
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(missing);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(missing);

  renderDetail();

  expect(await screen.findByRole("alert")).toHaveTextContent(
    `no custom benchmark ${BENCHMARK_ID}`,
  );
});
