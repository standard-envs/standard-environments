import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as datasetApi from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";

/* The Runs tab's table routes a clicked row, so the App Router has to exist. */
const routerPush = vi.hoisted(() => vi.fn());
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: routerReplace }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => window.location.pathname,
}));

// A test about the cap lowers it, so only the rows it asks about render.
const lowered = vi.hoisted(() => ({ cap: undefined as number | undefined }));

/* Stubs the real launcher with one that renders its exact props, so ticket
   172's mode/count contract can be asserted without driving a full launch. */
vi.mock("../../runs/benchmark-run-launcher", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../../runs/benchmark-run-launcher")>();
  return {
    ...actual,
    /** The real cap, unless the running test lowered it. */
    get MAX_SUBSET_TASKS() { return lowered.cap ?? actual.MAX_SUBSET_TASKS; },
    BenchmarkRunLauncher: (props: {
      taskSelection?: { mode: "all" } | { mode: "subset"; taskIds: readonly string[] };
      selectedTaskCount?: number;
      totalTaskCount?: number;
      resultKey?: string;
      onLaunchingChange?: (launching: boolean) => void;
    }) => (
      <section role="region" aria-label="Launch benchmark">
        <output data-testid="result-key">{props.resultKey}</output>
        <button type="button" onClick={() => props.onLaunchingChange?.(true)}>
          Start mocked launch
        </button>
        <button type="button" onClick={() => props.onLaunchingChange?.(false)}>
          Finish mocked launch
        </button>
        <span>
          {props.selectedTaskCount} of {props.totalTaskCount} tasks selected
        </span>
        <pre data-testid="task-selection">
          {JSON.stringify(props.taskSelection)}
        </pre>
        {/* Uncontrolled: its value survives only while the launcher stays mounted. */}
        <input aria-label="Launcher intent" />
      </section>
    ),
  };
});

/* The dialog has its own suite; here it only shows what the page handed it. */
vi.mock("@/components/fork-dialog", async () => {
  const { useState } = await import("react");
  return {
    ForkDialog: (props: {
      count: number;
      resolveTasks: (signal: AbortSignal) => Promise<readonly { id: string }[]>;
    }) => {
      const [ids, setIds] = useState<readonly string[] | null>(null);
      return (
        <section role="dialog" aria-label="Fork tasks">
          <span>fork count {props.count}</span>
          <button
            type="button"
            onClick={() =>
              void props
                .resolveTasks(new AbortController().signal)
                .then((tasks) => setIds(tasks.map((t) => t.id)))
            }
          >
            Resolve
          </button>
          {ids ? <pre data-testid="fork-ids">{JSON.stringify(ids)}</pre> : null}
        </section>
      );
    },
  };
});

import {
  APEX_AGENTS_ID,
  APEX_SECTORS,
  corpusPageButton,
  EMPTY_GROUP_PAGE,
  EMPTY_RUN_PAGE,
  manyTasksPage,
  renderDetail,
  task,
} from "./benchmark-detail.test-support";

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
    async (_datasetId, field) =>
      field === "domain"
        ? APEX_SECTORS
        : { items: [], total: 480, derived: false, truncated: false },
  );
  // Membership feeds the Tasks view's per-task run counts, so every scoped
  // render asks for it. Stubbed here so no test reaches the network for it;
  // the blocks that care about its content override this.
  vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
    ids: new Set<string>(),
    names: new Set<string>(),
    runCounts: new Map<string, number>(),
    truncated: false,
  });
  // The Runs tab reads the live runs API (ruling 6, 2026-08-27). Default to
  // an empty, deployed answer; the runs block below serves real rows.
  vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(EMPTY_RUN_PAGE);
  vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map());
  vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(EMPTY_RUN_PAGE);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(EMPTY_GROUP_PAGE);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  lowered.cap = undefined;
});

describe("BenchmarkDetail readiness", () => {
  it("blocks selecting a task the API reports as unrunnable, with its reason", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [
        {
          ...task(1),
          runReadiness: {
            runnable: false,
            admission: "needs_trust",
            reason: "Needs a trust receipt.",
          },
        },
        task(2),
      ],
      total: 2,
      limit: 50,
      offset: 0,
    });
    renderDetail(APEX_AGENTS_ID);
    const blocked = await screen.findByRole("checkbox", { name: "Select Task 1" });
    expect(blocked).toBeDisabled();
    expect(blocked).toHaveAttribute("title", "Needs a trust receipt.");
    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeEnabled();
    await userEvent.click(screen.getByRole("checkbox", { name: "Select all tasks on this page" }));
    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeChecked();
    expect(blocked).not.toBeChecked();
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();
  });

  it("drops a picked task from the launch once a refetch reports it unrunnable", async () => {
    const blockedNow = {
      ...task(1),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const page = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)], total: 2, limit: 50, offset: 0,
    });
    const { client } = renderDetail(APEX_AGENTS_ID);
    await userEvent.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
    page.mockResolvedValue({ items: [blockedNow, task(2)], total: 2, limit: 50, offset: 0 });
    await act(() => client.invalidateQueries());

    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    expect(screen.getByTestId("task-selection").textContent).toContain(task(2).id);
    expect(screen.getByTestId("task-selection").textContent).not.toContain(task(1).id);
  });

  it("keeps a blocked pick out of the launch after paging away from its row", async () => {
    const blockedNow = {
      ...task(1),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    let firstPage = [task(1), task(2)];
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) => ({
      items: (query?.offset ?? 0) === 0 ? firstPage : [task(51)],
      total: 120, limit: 50, offset: query?.offset ?? 0,
    }));
    const user = userEvent.setup();
    const { client } = renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
    firstPage = [blockedNow, task(2)];
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    await user.click(corpusPageButton("Next page"));
    await screen.findByRole("checkbox", { name: "Select Task 51" });

    const launch = screen.getByTestId("task-selection").textContent ?? "";
    expect(launch).toContain(task(2).id);
    expect(launch).not.toContain(task(1).id);
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();
  });

  it("ends an all-mode selection when a visited page turns out to hold a blocked task", async () => {
    const blocked = {
      ...task(51),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) => ({
      items: (query?.offset ?? 0) === 0 ? [task(1)] : [blocked],
      total: 120, limit: 50, offset: query?.offset ?? 0,
    }));
    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: /Select entire benchmark/ }));
    expect(screen.getByTestId("task-selection").textContent).toContain("all");
    await user.click(corpusPageButton("Next page"));
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();

    expect(screen.getByTestId("task-selection").textContent).not.toContain("all");
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();
  });

  it("forgets blocked tasks seen for another identity", async () => {
    const blocked = {
      ...task(51),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) => ({
      items:
        (query?.offset ?? 0) === 0
          ? [task(1)]
          : [identityStore.getSnapshot().userId === identityStore.PRESETS.contributor.userId ? blocked : task(51)],
      total: 120, limit: 50, offset: query?.offset ?? 0,
    }));
    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    await screen.findByRole("checkbox", { name: "Select Task 1" });
    await user.click(corpusPageButton("Next page"));
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    await user.click(corpusPageButton("Previous page"));
    await screen.findByRole("checkbox", { name: "Select Task 1" });
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();

    act(() => identityStore.setIdentity(identityStore.PRESETS.lab));

    expect(await screen.findByRole("button", { name: /Select entire benchmark/ })).toBeVisible();
  });

  it("drops the previous identity's blocked tasks still shown while the new page loads", async () => {
    const blocked = {
      ...task(2),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async () => ({
      items:
        identityStore.getSnapshot().userId === identityStore.PRESETS.contributor.userId
          ? [task(1), blocked]
          : [task(1), task(3)],
      total: 120, limit: 50, offset: 0,
    }));
    renderDetail(APEX_AGENTS_ID);
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();

    act(() => identityStore.setIdentity(identityStore.PRESETS.lab));

    await screen.findByRole("checkbox", { name: "Select Task 3" });
    expect(screen.getByRole("button", { name: /Select entire benchmark/ })).toBeVisible();
  });

  it("keeps a launch's result key through a readiness refresh, while a relaunch submits runnable picks", async () => {
    const blockedNow = {
      ...task(1),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    let rows = [task(1), task(2), task(3)];
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async () => ({
      items: rows, total: 3, limit: 50, offset: 0,
    }));
    const user = userEvent.setup();
    const { client } = renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
    const selection = () => JSON.parse(screen.getByTestId("task-selection").textContent ?? "{}");
    const resultKey = () => screen.getByTestId("result-key").textContent;
    const launched = JSON.stringify({ mode: "subset", taskIds: [task(1).id, task(2).id] });
    expect(resultKey()).toBe(launched);

    await user.click(screen.getByRole("button", { name: "Start mocked launch" }));
    rows = [blockedNow, task(2), task(3)];
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Finish mocked launch" }));
    // The result stays under the launched key; the next launch would send only Task 2.
    expect(resultKey()).toBe(launched);
    expect(selection()).toEqual({ mode: "subset", taskIds: [task(2).id] });

    await user.click(screen.getByRole("checkbox", { name: "Select Task 3" }));
    const picked = { mode: "subset", taskIds: [task(2).id, task(3).id] };
    expect(selection()).toEqual(picked);
    expect(resultKey()).toBe(JSON.stringify(picked));
  });

  it("returns a pick to the launch once a refetch reports it runnable again", async () => {
    const blockedNow = {
      ...task(1),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    let rows = [task(1), task(2)];
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async () => ({
      items: rows, total: 2, limit: 50, offset: 0,
    }));
    const user = userEvent.setup();
    const { client } = renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
    rows = [blockedNow, task(2)];
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    expect(screen.queryByText(/outside this page/)).toBeNull();
    rows = [task(1), task(2)];
    await act(() => client.invalidateQueries());

    await waitFor(() => expect(screen.queryByText(/not runnable/)).toBeNull());
    expect(screen.getByTestId("task-selection").textContent).toContain(task(1).id);
  });


  it("frees a subset slot when a picked task at the subset cap turns unrunnable", async () => {
    lowered.cap = 5;
    const blockedNow = {
      ...task(1),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    let first = manyTasksPage(0, 5, 60);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [], total: 60, derived: false, truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) =>
      (query?.offset ?? 0) === 0 ? first : manyTasksPage(5, 2, 60),
    );
    const user = userEvent.setup();
    const { client } = renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select all tasks on this page" }));
    expect(screen.getByText("5 of 60 tasks selected")).toBeVisible();
    first = { ...first, items: [blockedNow, ...first.items.slice(1)] };
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    await user.click(corpusPageButton("Next page"));

    const freed = await screen.findByRole("checkbox", { name: "Select Task 6" });
    expect(freed).toBeEnabled();
    expect(screen.getByText("4 of 60 tasks selected")).toBeVisible();
    expect(screen.queryByText(/subset limit is reached/)).toBeNull();
    await user.click(freed);
    expect(freed).toBeChecked();
    expect(screen.getByText("5 of 60 tasks selected")).toBeVisible();
  });

});
