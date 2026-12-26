import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";

import type { BenchmarkSource } from "@/data/run-groups-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as identityStore from "@/lib/identity-store";

import { MAX_SUBSET_TASKS } from "../../../runs/benchmark-run-launcher";

const routerPush = vi.hoisted(() => vi.fn());
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: routerReplace }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => window.location.pathname,
}));

// A test about the cap or the pages lowers them, so only the rows it asks about render.
const lowered = vi.hoisted(() => ({ cap: undefined as number | undefined, page: undefined as number | undefined }));
vi.mock("@/lib/zero-custom-members", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-custom-members")>();
  return {
    ...actual,
    /** The real default page size, unless the running test lowered it. */
    get DEFAULT_MEMBER_PAGE_SIZE() { return lowered.page ?? actual.DEFAULT_MEMBER_PAGE_SIZE; },
  };
});
/* Both run surfaces have their own suites; here they only echo their props. */
vi.mock("../../../runs/benchmark-run-launcher", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../runs/benchmark-run-launcher")>();
  return {
    ...actual,
    /** The real cap, unless the running test lowered it. */
    get MAX_SUBSET_TASKS() { return lowered.cap ?? actual.MAX_SUBSET_TASKS; },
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
  };
});
vi.mock("../../../runs/benchmark-runs", () => ({
  /** The runs view, reduced to the source it was handed. */
  BenchmarkRuns: (props: { source: BenchmarkSource }) => (
    <p>runs for {props.source.kind} {props.source.id}</p>
  ),
}));

import {
  BENCHMARK_ID,
  member,
  renderDetail,
  serve,
} from "./custom-benchmark-detail.test-support";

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
  Object.assign(lowered, { cap: undefined, page: undefined });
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
};

it("disables the header select-all when every member is not runnable", async () => {
  serve([1, 2].map((i) => ({ ...member(i), task: { ...member(i).task, runReadiness: blockedReadiness } })));

  renderDetail();
  expect(await screen.findByRole("checkbox", { name: "Select every task" })).toBeDisabled();
});

it("refuses a header select-all that would exceed the subset cap when a member is blocked", async () => {
  Object.assign(lowered, { cap: 4, page: 3 });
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

it("frees a subset slot when a picked member at the subset cap turns unrunnable", async () => {
  Object.assign(lowered, { cap: 4, page: 3 });
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  serve(members);
  const user = userEvent.setup();

  const { client } = renderDetail();
  // Every member, then two unticked: a subset exactly at the cap.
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
});

it("keeps a held launch's result shown when a refresh takes the live picks past the cap", async () => {
  Object.assign(lowered, { cap: 4, page: 3 });
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  serve(members);
  const user = userEvent.setup();
  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

  // One member turns unrunnable: the all-mode launch is now a 501-task live subset.
  serve([{ ...members[0], task: { ...members[0].task, runReadiness: blockedReadiness } }, ...members.slice(1)]);
  await act(() => client.invalidateQueries());
  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Finish mocked launch" }));

  expect(screen.getByRole("region", { name: "Launch benchmark" })).toBeVisible();
  expect(screen.getByTestId("result-key").textContent).toBe(JSON.stringify({ mode: "all" }));
});

it("lets the header clear a selection whose only pick turned unrunnable past the cap", async () => {
  Object.assign(lowered, { cap: 4, page: 3 });
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  serve(members);
  const user = userEvent.setup();
  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  serve([{ ...members[0], task: { ...members[0].task, runReadiness: blockedReadiness } }, ...members.slice(1)]);
  await act(() => client.invalidateQueries());
  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();

  const header = screen.getByRole("checkbox", { name: "Select every task" });
  expect(header).toBeEnabled();
  await user.click(header);

  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).not.toBeChecked();
});
