import { QueryClient } from "@tanstack/react-query";
import { installTestDialog } from "@/components/training-export/test-dialog";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { CorpusQuery, CorpusTaskPage } from "@/data/dataset-client";
import { formatViewerTimestamp } from "@/lib/utils";
import * as datasetApi from "@/data/dataset-client";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import type { Run } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";
import type { ZeroCanonicalMember } from "@/lib/zero-reads";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

import { BenchmarkDetail } from "./benchmark-detail";

/* The Runs tab's table routes a clicked row, so the App Router has to exist. */
const routerPush = vi.hoisted(() => vi.fn());
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroCanonicalMemberPage: vi.fn(),
  useZeroRunsByFamily: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: routerReplace }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => window.location.pathname,
}));

/* Stubs the real launcher with one that renders its exact props, so ticket
   172's mode/count contract can be asserted without driving a full launch. */
vi.mock("../../runs/benchmark-run-launcher", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../../runs/benchmark-run-launcher")>();
  return {
    ...actual,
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
  AGENCY_BENCH_ID,
  AGENCY_SECTORS,
  APEX_AGENTS_ID,
  APEX_SECTORS,
  CATEGORIES,
  corpusPage,
  corpusPageButton,
  datasetDetail,
  EMPTY_GROUP_PAGE,
  EMPTY_RUN_PAGE,
  manyTasksPage,
  renderDetail,
  run,
  selectionButton,
  task,
} from "./benchmark-detail.test-support";
import { emitChange, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { revealInApp } from "@/lib/docs-reveal.test-support";
import { useZeroCanonicalMemberPage, useZeroRunsByFamily } from "@/lib/zero-reads";

/** A batch page as the server sends it when it has no totals to report. */
const NO_RUN_TOTALS = { configurations: [], gradeCounts: {}, scoresUpdating: false, scoresStale: false } as const;

beforeEach(() => {
  vi.mocked(useZeroCanonicalMemberPage).mockReset();
  vi.mocked(useZeroRunsByFamily).mockReset();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
    async (_datasetId, field) =>
      field === "domain"
        ? APEX_SECTORS
        : { items: [], total: 480, derived: false, truncated: false },
  );
  // The derived corpus still reads its membership counts through the names walk.
  vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
    ids: new Set<string>(),
    names: new Set<string>(),
    runCounts: new Map<string, number>(), gradedTrialCounts: new Map<string, number>(),
    truncated: false,
  });
  // Task orgs that are people are named by one names read; no account by default.
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
  // The Runs tab reads the live runs API (ruling 6, 2026-08-27). Default to
  // an empty, deployed answer; the runs block below serves real rows.
  vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(EMPTY_RUN_PAGE);
  vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map());
  vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(EMPTY_RUN_PAGE);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(EMPTY_GROUP_PAGE);
});

afterEach(() => {
  window.history.replaceState(null, "", "/");
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});


describe("BenchmarkDetail", () => {
  it("reads a personal org in the Tasks table as the person, with the raw org/name on hover", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1, "dev-contributor"), task(2)],
      total: 2,
      limit: 50,
      offset: 0,
    });
    const names = vi.mocked(personNamesApi.fetchPersonNames).mockResolvedValue(
      new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
    );

    renderDetail(APEX_AGENTS_ID);

    const label = await screen.findByTitle("dev-contributor/apex-1");
    expect(label).toHaveTextContent("Dev Contributor/apex-1");
    expect(names).toHaveBeenCalledWith(["apex-agents", "dev-contributor"], expect.any(AbortSignal));
    expect(screen.getByText("apex-agents/")).toBeInTheDocument();
  });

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

  it("keeps optional metadata available without crowding the default table", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)], total: 1, limit: 50, offset: 0,
    });
    renderDetail(APEX_AGENTS_ID);
    await screen.findByRole("checkbox", { name: "Select Task 1" });
    expect(screen.queryByRole("columnheader", { name: "Digest" })).toBeNull();
    await userEvent.click(screen.getByRole("checkbox", { name: "Show task metadata" }));
    for (const name of ["Difficulty", "Apps", "Digest"]) {
      expect(screen.getByRole("columnheader", { name })).toBeVisible();
    }
    expect(screen.getByTitle(task(1).digest)).toBeVisible();
    await userEvent.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
    await userEvent.click(screen.getByRole("checkbox", { name: "Show task metadata" }));
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    expect(screen.queryByRole("columnheader", { name: "Digest" })).toBeNull();
  });

  it("selects benchmark tasks from checkboxes in the task column", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 2,
      limit: 50,
      offset: 0,
    });
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);

    expect(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Select Task 1" }),
    ).not.toBeChecked();
    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();

    await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

    expect(screen.getByText("1 of 480 tasks selected")).toBeVisible();
    expect(screen.getByRole("region", { name: "Launch benchmark" })).toBeVisible();
  });

  it("keeps the launcher's picks when the last task is unselected and another is picked", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 480,
      limit: 50,
      offset: 0,
    });
    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);

    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.type(screen.getByRole("textbox", { name: "Launcher intent" }), "claude-code");
    await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();

    await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
    expect(screen.getByRole("textbox", { name: "Launcher intent" })).toHaveValue(
      "claude-code",
    );
  });

  it("keeps explicit task selection across pages and taxonomy filters", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => ({
        items: [
          query?.domain === "Investment Banking"
            ? task(101)
            : task((query?.offset ?? 0) + 1),
        ],
        total: query?.domain ? 37 : 480,
        limit: 50,
        offset: query?.offset ?? 0,
      }),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(
      await screen.findByRole("checkbox", { name: "Select Task 1" }),
    );
    await user.click(corpusPageButton("Next page"));
    await user.click(
      await screen.findByRole("checkbox", { name: "Select Task 51" }),
    );

    expect(screen.getByText("2 of 480 tasks selected")).toBeVisible();
    await user.selectOptions(screen.getByRole("combobox", { name: "Domain" }), "Investment Banking");

    expect(
      await screen.findByRole("checkbox", { name: "Select Task 101" }),
    ).not.toBeChecked();
    expect(screen.getByText("2 of 480 tasks selected")).toBeVisible();
  });

  it("does not carry task selection into a different benchmark", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) =>
        query?.datasetId === AGENCY_BENCH_ID
          ? { items: [task(9)], total: 14, limit: 50, offset: 0 }
          : { items: [task(1)], total: 480, limit: 50, offset: 0 },
    );
    const user = userEvent.setup();
    const view = renderDetail(APEX_AGENTS_ID);

    await user.click(
      await screen.findByRole("checkbox", { name: "Select Task 1" }),
    );
    expect(screen.getByText("1 of 480 tasks selected")).toBeVisible();

    view.rerender(<BenchmarkDetail datasetId={AGENCY_BENCH_ID} />);

    expect(
      await screen.findByRole("checkbox", { name: "Select Task 9" }),
    ).not.toBeChecked();
    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
  });

  it("does not carry task selection into a different user", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 480,
      limit: 50,
      offset: 0,
    });
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.type(screen.getByRole("textbox", { name: "Search" }), "needle");
    await user.click(
      await screen.findByRole("checkbox", { name: "Select Task 1" }),
    );
    expect(screen.getByText("1 of 480 tasks selected")).toBeVisible();

    act(() => identityStore.setIdentity(identityStore.PRESETS.lab));

    expect(
      await screen.findByRole("checkbox", { name: "Select Task 1" }),
    ).not.toBeChecked();
    expect(screen.getByRole("textbox", { name: "Search" })).toHaveValue(
      "needle",
    );
    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
  });

  /* Ticket 172: replaces the retired "whole benchmark" and "off-page
     all-selection" tests, which enshrined the page-checkbox bug. */
  it("selects exactly the visible 50-row page from the TASK header, never the whole 200-task benchmark", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 200,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      manyTasksPage(0, 50, 200),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    const header = await screen.findByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(header).not.toBeChecked();

    await user.click(header);

    expect(screen.getByText("50 of 200 tasks selected")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select Task 50" })).toBeChecked();
    expect(header).toBeChecked();
    expect((header as HTMLInputElement).indeterminate).toBe(false);

    await user.click(header);

    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).not.toBeChecked();
  });

  it("marks the header checkbox indeterminate for a partial page but not for an unrelated page", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => manyTasksPage(query?.offset ?? 0, 50, 200),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 5" }));

    const firstPageHeader = screen.getByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(firstPageHeader).not.toBeChecked();
    expect((firstPageHeader as HTMLInputElement).indeterminate).toBe(true);

    await user.click(corpusPageButton("Next page"));

    const secondPageHeader = await screen.findByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(secondPageHeader).not.toBeChecked();
    expect((secondPageHeader as HTMLInputElement).indeterminate).toBe(false);
  });

  it("accumulates deliberate header selections across pages and preserves the other page on uncheck", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => manyTasksPage(query?.offset ?? 0, 50, 200),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();

    await user.click(corpusPageButton("Next page"));
    expect(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    ).not.toBeChecked();

    await user.click(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("100 of 480 tasks selected")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 51" })).toBeChecked();

    await user.click(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();

    await user.click(corpusPageButton("Previous page"));
    expect(await screen.findByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    ).toBeChecked();
  });

  it("keeps the selection when the page size changes and scopes the next header click to the new page", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const limit = query?.limit ?? 50;
        return manyTasksPage(query?.offset ?? 0, limit, 200, limit);
      },
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    const pageSize = screen.getByLabelText("per page");
    expect(pageSize).toHaveValue("50");
    expect(Array.from((pageSize as HTMLSelectElement).options).map((option) => option.value)).toEqual([
      "50",
      "100",
      "200",
      "500",
    ]);
    expect(await screen.findByText("1–50 of 200")).toBeVisible();
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();

    await user.click(corpusPageButton("Next page"));
    expect(await screen.findByText("51–100 of 200")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 51" })).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: "Select Task 1" })).toBeNull();

    await user.selectOptions(pageSize, "100");
    expect(await screen.findByText("1–100 of 200")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 100" })).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: "Select Task 101" })).toBeNull();

    // Resizing alone must not have added or removed a single selected ID —
    // the same 50 stay selected even though the page now renders 100 rows.
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();
    const header = screen.getByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(header).not.toBeChecked();
    expect((header as HTMLInputElement).indeterminate).toBe(true);

    await user.click(header);

    // The click reaches only the 100 rendered IDs — it adds rows 51-100,
    // never a row outside what this page size actually shows.
    expect(screen.getByText("100 of 480 tasks selected")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 51" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select Task 100" })).toBeChecked();
  });

  it("selects only the visible filtered page from the header, not all filtered matches", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) =>
        query?.domain === "Investment Banking"
          ? manyTasksPage(500, 50, 120)
          : manyTasksPage(0, 50, 480),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await screen.findByRole("checkbox", { name: "Select Task 1" });
    await user.selectOptions(screen.getByRole("combobox", { name: "Domain" }), "Investment Banking");
    await screen.findByRole("checkbox", { name: "Select Task 501" });

    await user.click(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    );

    expect(screen.getByRole("checkbox", { name: "Select Task 501" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select Task 550" })).toBeChecked();
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();
  });

  it("cannot select from an empty page — the header control does not exist to click", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [],
      total: 0,
      limit: 50,
      offset: 0,
    });

    renderDetail(APEX_AGENTS_ID);

    expect(
      await screen.findByText("No tasks match this filter."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "Select all tasks on this page" }),
    ).not.toBeInTheDocument();
  });

  it("clears every explicit selection across pages with the Clear selection action", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => manyTasksPage(query?.offset ?? 0, 50, 200),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    await user.click(corpusPageButton("Next page"));
    await screen.findByRole("checkbox", { name: "Select Task 51" });
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("100 of 480 tasks selected")).toBeVisible();

    await user.click(selectionButton("Clear selection"));

    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
    expect(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    ).not.toBeChecked();

    await user.click(corpusPageButton("Previous page"));
    expect(
      await screen.findByRole("checkbox", { name: "Select Task 1" }),
    ).not.toBeChecked();
  });

  it("does not let a slow response for an abandoned page leak into the header's current selection", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    let resolveSecondPage: ((value: CorpusTaskPage) => void) | undefined;
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      (query) => {
        const offset = query?.offset ?? 0;
        if (offset === 0) return Promise.resolve(manyTasksPage(0, 50, 200));
        return new Promise<CorpusTaskPage>((resolve) => {
          resolveSecondPage = resolve;
        });
      },
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await screen.findByRole("checkbox", { name: "Select Task 1" });

    await user.click(corpusPageButton("Next page"));
    // The offset-50 request is still in flight; `useCorpusTasks` renders
    // page one's rows via placeholder data (web/src/data/hooks.ts) until it
    // resolves, so this click can only reach what is actually on screen.
    await user.click(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();

    await act(async () => {
      resolveSecondPage?.(manyTasksPage(50, 50, 200));
    });

    expect(
      await screen.findByRole("checkbox", { name: "Select Task 51" }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    ).not.toBeChecked();
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();
  });

  /* PR 232 review: a >500-task benchmark still needs a full-launch path,
     separate from the page-scoped header (ticket 172). */
  it("offers a separate Select entire benchmark control that emits mode \"all\", distinct from the page header", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      manyTasksPage(0, 50, 600),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    const wholeBenchmarkButton = await waitFor(() =>
      selectionButton("Select entire benchmark (600 tasks)"),
    );

    // The header reaches only the page — a >500-task benchmark cannot be
    // fully selected through it, and it never emits mode "all".
    await user.click(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("50 of 600 tasks selected")).toBeVisible();
    const afterHeaderClick = JSON.parse(
      screen.getByTestId("task-selection").textContent ?? "null",
    );
    expect(afterHeaderClick.mode).toBe("subset");
    expect(afterHeaderClick.taskIds).toHaveLength(50);

    await user.click(wholeBenchmarkButton);

    expect(screen.getByText("All 600 tasks selected.")).toBeVisible();
    expect(screen.getByText("600 of 600 tasks selected")).toBeVisible();
    expect(screen.getByTestId("task-selection").textContent).toBe(
      JSON.stringify({ mode: "all" }),
    );

    // While whole-benchmark mode is on, the page's own controls are inert.
    const header = screen.getByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(header).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeDisabled();
  });

  it("forks one row from its own Fork button", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      manyTasksPage(0, 3, 3),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "Fork apex-agents/apex-2" }));

    const dialog = screen.getByRole("dialog", { name: "Fork tasks" });
    expect(dialog).toHaveTextContent("fork count 1");
    await user.click(within(dialog).getByRole("button", { name: "Resolve" }));
    expect(await screen.findByTestId("fork-ids")).toHaveTextContent(
      JSON.stringify([task(2).id]),
    );
  });

  it("forks a whole benchmark by paging every task id in", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query: CorpusQuery = {}) => {
        // /tasks is newest first, the reverse of the publication's corpus order.
        const page = manyTasksPage(0, query.limit === 500 ? 600 : 50, 600, query.limit);
        return query.limit === 500
          ? { ...page, items: [...page.items].reverse().slice(query.offset ?? 0, (query.offset ?? 0) + 500), offset: query.offset ?? 0 }
          : page;
      },
    );
    const load = vi
      .spyOn(datasetApi, "fetchPublicationTaskPage")
      .mockImplementation(async (_datasetId, window) =>
        manyTasksPage(window.offset, Math.min(500, 600 - window.offset), 600, 500),
      );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(
      await waitFor(() => selectionButton("Select entire benchmark (600 tasks)")),
    );
    await user.click(selectionButton("Fork selected (600)"));
    await user.click(screen.getByRole("button", { name: "Resolve" }));

    const ids = JSON.parse((await screen.findByTestId("fork-ids")).textContent ?? "[]");
    // Code review, PR 576: forks follow the publication's corpus order, not /tasks'.
    expect(ids).toHaveLength(600);
    expect(ids[0]).toBe(task(1).id);
    expect(ids[599]).toBe(task(600).id);
    expect(load).toHaveBeenCalledWith(APEX_AGENTS_ID, { limit: 500, offset: 0 }, expect.any(AbortSignal));
    expect(load).toHaveBeenCalledWith(APEX_AGENTS_ID, { limit: 500, offset: 500 }, expect.any(AbortSignal));
  });

  // Code review, PR 576: membership is keyed by ordinal, so a task can appear twice;
  // a repeat must fork once and must not shift the paging offset.
  it("forks a task a publication holds twice only once", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(manyTasksPage(0, 50, 600));
    const load = vi
      .spyOn(datasetApi, "fetchPublicationTaskPage")
      .mockImplementation(async (_datasetId, window) => {
        const page = manyTasksPage(window.offset, Math.min(500, 600 - window.offset), 600, 500);
        return window.offset === 500 ? { ...page, items: [task(1), ...page.items.slice(1)] } : page;
      });
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(
      await waitFor(() => selectionButton("Select entire benchmark (600 tasks)")),
    );
    await user.click(selectionButton("Fork selected (600)"));
    await user.click(screen.getByRole("button", { name: "Resolve" }));

    const ids = JSON.parse((await screen.findByTestId("fork-ids")).textContent ?? "[]");
    expect(ids).toHaveLength(599);
    expect(new Set(ids).size).toBe(599);
    expect(load).toHaveBeenCalledTimes(2);
  });

  // Code review, PR 577: the selection stayed editable while a launch was in flight,
  // and changing it hid the outcome of runs already created for the old selection.
  it("holds the selection while a launch is in flight", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(manyTasksPage(0, 3, 3));
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Clear selection" })).toBeDisabled();
  });

  it("offers no Fork to a read-only identity", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      manyTasksPage(0, 3, 3),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));

    expect(screen.queryByRole("button", { name: /^Fork/ })).not.toBeInTheDocument();
  });

  it("lets Clear selection turn off whole-benchmark mode and re-enable the page controls", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      manyTasksPage(0, 50, 600),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(
      await waitFor(() => selectionButton("Select entire benchmark (600 tasks)")),
    );
    expect(screen.getByText("All 600 tasks selected.")).toBeVisible();

    await user.click(selectionButton("Clear selection"));

    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
    expect(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    ).not.toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "Select Task 1" }),
    ).not.toBeChecked();
  });

  /* PR 232 review: an enabled header must never add a partial, iteration-
     order-dependent prefix once the 500-task subset cap is close. */
  it("disables the header checkbox, with an explanatory title, when the page cannot fit under the 500-task cap", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const offset = query?.offset ?? 0;
        if (offset === 0) return manyTasksPage(0, 460, 600, 500);
        return manyTasksPage(460, 50, 600, 500);
      },
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.selectOptions(await screen.findByLabelText("per page"), "500");
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("460 of 600 tasks selected")).toBeVisible();

    await user.click(corpusPageButton("Next page"));
    const header = await screen.findByRole("checkbox", {
      name: "Select all tasks on this page",
    });

    // Zero selected on this page, and it cannot fit — stays disabled.
    expect(header).toBeDisabled();
    expect(header).toHaveAttribute(
      "title",
      expect.stringContaining("500-task subset limit"),
    );
    // No partial add: the selection is still exactly the 460 from page one.
    expect(screen.getByText("460 of 600 tasks selected")).toBeVisible();
  }, 60000);

  it("frees a subset slot when a picked task at the 500-task cap turns unrunnable", async () => {
    const blockedNow = {
      ...task(1),
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt." },
    };
    let first = manyTasksPage(0, 500, 600, 500);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [], total: 600, derived: false, truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) =>
      (query?.offset ?? 0) === 0 ? first : manyTasksPage(500, 100, 600, 500),
    );
    const user = userEvent.setup();
    const { client } = renderDetail(APEX_AGENTS_ID);
    await user.selectOptions(await screen.findByLabelText("per page"), "500");
    await user.click(await screen.findByRole("checkbox", { name: "Select all tasks on this page" }));
    expect(screen.getByText("500 of 600 tasks selected")).toBeVisible();
    first = { ...first, items: [blockedNow, ...first.items.slice(1)] };
    await act(() => client.invalidateQueries());
    expect(await screen.findByText("not runnable: Needs a trust receipt.")).toBeVisible();
    await user.click(corpusPageButton("Next page"));

    const freed = await screen.findByRole("checkbox", { name: "Select Task 501" });
    expect(freed).toBeEnabled();
    expect(screen.getByText("499 of 600 tasks selected")).toBeVisible();
    expect(screen.queryByText(/subset limit is reached/)).toBeNull();
    await user.click(freed);
    expect(freed).toBeChecked();
    expect(screen.getByText("500 of 600 tasks selected")).toBeVisible();
  }, 60000);

  it("still allows unselecting a fully or partially selected page sitting at the 500-task cap", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const offset = query?.offset ?? 0;
        return offset === 0
          ? manyTasksPage(0, 499, 600, 500)
          : manyTasksPage(499, 100, 600, 500);
      },
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.selectOptions(await screen.findByLabelText("per page"), "500");
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("499 of 600 tasks selected")).toBeVisible();

    // One free slot remains: select exactly one row on page two, leaving it
    // partially selected (1 of 100) and the benchmark sitting at the cap.
    await user.click(corpusPageButton("Next page"));
    await user.click(
      await screen.findByRole("checkbox", { name: "Select Task 500" }),
    );
    expect(screen.getByText("500 of 600 tasks selected")).toBeVisible();

    // A partially selected page stays enabled even though it cannot fit —
    // clicking it removes this page's row rather than adding the other 99.
    const partialHeader = screen.getByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(partialHeader).not.toBeDisabled();
    expect(partialHeader).not.toBeChecked();
    expect((partialHeader as HTMLInputElement).indeterminate).toBe(true);

    await user.click(partialHeader);

    expect(screen.getByText("499 of 600 tasks selected")).toBeVisible();
    expect(
      screen.getByRole("checkbox", { name: "Select Task 500" }),
    ).not.toBeChecked();
    // Now empty and still unable to fit — the header goes back to disabled.
    expect(
      screen.getByRole("checkbox", { name: "Select all tasks on this page" }),
    ).toBeDisabled();

    await user.click(corpusPageButton("Previous page"));
    const header = await screen.findByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(header).toBeChecked();
    expect(header).not.toBeDisabled();

    await user.click(header);

    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).not.toBeChecked();
  }, 60000);

  it("removes rather than adds when a partially selected page cannot fit under the cap", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 600,
      derived: false,
      truncated: false,
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const offset = query?.offset ?? 0;
        if (offset === 0) return manyTasksPage(0, 50, 600);
        return manyTasksPage(50, 455, 600, 455);
      },
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    // One selected row on a 50-row page — 49 unselected on it.
    await user.click(
      await screen.findByRole("checkbox", { name: "Select Task 1" }),
    );

    // Select 455 rows elsewhere: 456 total leaves 44 slots for 49 unselected
    // rows. This remains below the cap, unlike the exact-500 case above.
    await user.click(corpusPageButton("Next page"));
    await screen.findByRole("checkbox", { name: "Select Task 51" });
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("456 of 600 tasks selected")).toBeVisible();

    await user.click(corpusPageButton("Previous page"));
    await screen.findByRole("checkbox", { name: "Select Task 1" });
    const header = await screen.findByRole("checkbox", {
      name: "Select all tasks on this page",
    });
    expect(header).not.toBeDisabled();
    expect((header as HTMLInputElement).indeterminate).toBe(true);

    await user.click(header);

    // Removed the one selected row — never added the other 49.
    expect(screen.getByText("455 of 600 tasks selected")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
  }, 15000);

  it("shows the real window against the corpus total", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail();

    expect(await screen.findByText("1–1 of 480")).toBeInTheDocument();
    expect(screen.getByText("Task 1")).toBeInTheDocument();
  });

  it("links each row, by name and by Open, to the one task page", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail();

    expect(await screen.findByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      "/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    );
    expect(screen.getByRole("link", { name: /Task 1/ })).toHaveAttribute(
      "href",
      "/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    );
    expect(screen.queryByRole("link", { name: "Inspect" })).toBeNull();
  });

  it("shows individual graded runs with zero grades, metadata, and exact links", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...task(1), name: "world131-ib-05", memberCounts: { runCount: 2, gradedTrialCount: 2 } }],
      total: 1,
      limit: 50,
      offset: 0,
    });
    vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (taskIds) =>
      new Map(taskIds.map((taskId) => [taskId, {
        items: [
          run({
            taskName: "world131-ib-05",
            model: "openai/gpt-5.5",
            evaluationConfigurations: [{
              digest: `sha256:${"a".repeat(64)}`,
              modelProvider: "openai",
              modelName: "gpt-5.5",
              modelQuantization: "fp8",
              harness: "codex",
              harnessVersion: "1.2.3",
              reasoningEffort: "xhigh",
              agentOptions: { reasoning_effort: "xhigh" },
              judge: {
                backend: "codex",
                model: "gpt-5.2",
                effort: "high",
                modelQuantization: null,
              },
            }],
          }),
          run({
            jobId: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c11",
            taskName: "world131-ib-05",
            status: "succeeded",
            reward: 0,
            costUsd: 0,
            startedAt: null,
            finishedAt: null,
            trialIds: ["a9e0665a-8b89-48f0-9d46-15ae31c9f440"],
            trialRewards: { "a9e0665a-8b89-48f0-9d46-15ae31c9f440": 0 },
            trialSummaries: { "a9e0665a-8b89-48f0-9d46-15ae31c9f440": {
              started_at: null, finished_at: null, agent: "codex", agent_version: null,
              model: null, reasoning_efforts: [], retained_metrics: null, cost_usd: 0,
            } },
          }),
        ],
        ...NO_RUN_TOTALS, hasMore: false,
        limit: 20,
        offset: 0,
      }])),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "2 graded trials" }));

    const table = await screen.findByRole("table", { name: "Graded runs" });
    expect(table.closest("td")).toHaveAttribute("colspan", "5");
    await userEvent.click(screen.getByRole("checkbox", { name: "Show task metadata" }));
    expect(table.closest("td")).toHaveAttribute("colspan", "8");
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    expect(within(table).getAllByRole("link", { name: "View run" })[0]).toHaveAttribute(
      "href", "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
    );
    expect(within(table).getByText("1.00")).toBeInTheDocument();
    expect(within(table).getByText("0.00")).toBeInTheDocument();
    expect(within(table).getByText("$0.00")).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "Date ran" })).toBeInTheDocument();
    expect(
      within(table).getAllByText(formatViewerTimestamp("2026-08-27T02:15:04Z")).length,
    ).toBeGreaterThan(0);
    expect(within(table).getByRole("columnheader", { name: "Model" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "Harness" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "Reasoning" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "Run elapsed" })).toBeInTheDocument();
    expect(within(table).getByText("gpt-5.5 · fp8")).toBeInTheDocument();
    expect(within(table).getByText("codex 1.2.3")).toBeInTheDocument();
    expect(within(table).getByText("xhigh")).toBeInTheDocument();
    const rows = within(table).getAllByRole("row");
    expect(within(rows[1]).getByText("2:37")).toBeInTheDocument();
    expect(within(rows[2]).getAllByRole("cell")[1]).toHaveTextContent("—");
    expect(screen.queryByText("recent activity")).not.toBeInTheDocument();
    expect(screen.queryByText("leaderboard")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Next graded runs" })).not.toBeInTheDocument();
    expect(runsApi.fetchTaskRunBatch).toHaveBeenCalledWith(
      ["00000001-ccea-4887-b7f7-d8e53cd0d2f3"], 20, expect.anything(), 0,
    );
  });

  it("reads an opened task family from Zero without a batch read", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const visible = task(1);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...visible, memberCounts: { runCount: 1, gradedTrialCount: 1 } }], total: 1, limit: 50, offset: 0,
    });
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch");
    vi.mocked(useZeroRunsByFamily).mockImplementation((family) => family === `apex-agents/${visible.name}` ? [{
      jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
      submittedAt: Date.parse("2026-08-27T02:15:00Z"),
      statusRank: 4,
      hasReward: true,
      bestReward: 1,
      graded: true,
      row: {
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", task_id: visible.id, task_name: visible.name,
        task_version: 1, task_org: visible.org, status: "succeeded", best_reward: 1, cost_usd: 0.1,
        submitted_at: "2026-08-27T02:15:00Z", submitted_by: "dev-contributor",
        trial_ids: ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f"],
      },
    }] : undefined);
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));

    const table = await screen.findByRole("table", { name: "Graded runs" });
    expect(within(table).getByRole("link", { name: "View run" })).toHaveAttribute("href", "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f");
    expect(useZeroRunsByFamily).toHaveBeenCalledWith(`apex-agents/${visible.name}`, true);
    expect(batch).not.toHaveBeenCalled();
  });

  it("keeps show-all graded runs beside the table while tasks are selected", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const tasks = [task(1), task(2)];
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: tasks.map((item) => ({ ...item, memberCounts: { runCount: 1, gradedTrialCount: 1 } })), total: 2, limit: 50, offset: 0,
    });
    const pages = new Map(tasks.map((item) => [
      item.id,
      { items: [run({ taskId: item.id })], ...NO_RUN_TOTALS, hasMore: item.id === tasks[0].id, limit: 20, offset: 0 },
    ]));
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (_taskIds, _limit, _signal, offset = 0) =>
      offset ? new Map([[tasks[0].id, {
        items: [run({ jobId: "older", taskId: tasks[0].id })],
        ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset,
      }]]) : pages,
    );
    const individual = vi.spyOn(runsApi, "fetchRuns");
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    const selectedRunResults = screen.getByRole("group", {
      name: "Selected task run results",
    });
    expect(screen.getAllByRole("button", { name: "Show all graded runs" })).toHaveLength(1);
    await user.click(within(selectedRunResults).getByRole("button", {
      name: "Show all graded runs",
    }));

    expect(await screen.findAllByRole("table", { name: "Graded runs" })).toHaveLength(2);
    // One shared continuation read serves both opened expansions.
    expect(batch).toHaveBeenCalledTimes(1);
    const [opened, limit, , offset] = batch.mock.calls[0] ?? [];
    expect([...(opened ?? [])].sort()).toEqual(tasks.map((item) => item.id).sort());
    expect(limit).toBe(20);
    expect(offset).toBe(0);
    expect(individual).not.toHaveBeenCalled();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: /Select entire benchmark/ })).toBeInTheDocument();

    fireEvent.scroll(screen.getAllByRole("region", { name: /Graded runs for task/ })[0]);
    await vi.waitFor(() => expect(batch).toHaveBeenCalledWith(
      [tasks[0].id], 20, expect.anything(), 20,
    ));
    expect(batch).toHaveBeenCalledTimes(2);
    expect(individual).not.toHaveBeenCalled();
    await waitFor(() => expect(within(screen.getAllByRole("table", { name: "Graded runs" })[0]).getAllByRole("row")).toHaveLength(3));
  });

  it("opens every counted-page task with a run, graded trial or not", async () => {
    const tasks = [task(1), task(2), task(3)];
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: tasks.map((item, index) => ({ ...item, memberCounts: {
        runCount: index === 1 ? 7 : 0, gradedTrialCount: index === 0 ? 5 : 0,
      } })), total: 3, limit: 50, offset: 0,
    });
    const names = vi.spyOn(datasetApi, "fetchBenchmarkTaskNames");
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[tasks[0].id, {
      items: [run({ taskId: tasks[0].id })], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0,
    }], [tasks[1].id, {
      items: [run({ taskId: tasks[1].id, jobId: "3990fc52-2a51-4a02-9a8a-000000000002", reward: null, imported: { trialId: "55555555-5555-4555-8555-000000000002", sourceTrialId: null, label: "partial", executed: null,
        earned: null, available: null, usageUsd: null, unpriced: null, comparison: null } })],
      ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0,
    }]]));
    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    expect(await screen.findByRole("button", { name: "5 graded trials" })).toBeInTheDocument();
    // Task 2 holds runs and no graded trial, as an unfinished import does; task 3 holds nothing.
    expect(screen.getAllByLabelText("0 graded trials")).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "0 graded trials" })).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Show all graded runs" }));
    await waitFor(() => expect(batch).toHaveBeenCalledTimes(1));
    expect(batch).toHaveBeenCalledWith([tasks[0].id, tasks[1].id], 20, expect.anything(), 0);
    expect(await screen.findAllByRole("table", { name: "Graded runs" })).toHaveLength(2);
    expect(within(screen.getByRole("region", { name: `Graded runs for task ${tasks[1].id}` })).getByText("partial")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Graded trials" })).toBeInTheDocument();
    expect(names).not.toHaveBeenCalled();
  });

  it("shows an ungraded import from the ordinary batch when its zero is opened", async () => {
    const item = task(1);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...item, memberCounts: { runCount: 1, gradedTrialCount: 0 } }], total: 1, limit: 50, offset: 0,
    });
    const attempt = run({ taskId: item.id, imported: { trialId: "55555555-5555-4555-8555-000000000002", sourceTrialId: null, label: "ungraded", executed: null, earned: null, available: null, usageUsd: null, unpriced: null, comparison: null }, reward: null, costUsd: null });
    vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[item.id, {
      items: [attempt], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0,
    }]]));
    renderDetail(APEX_AGENTS_ID);
    await userEvent.setup().click(await screen.findByRole("button", { name: "0 graded trials" }));
    const table = await screen.findByRole("table", { name: "Graded runs" });
    expect(within(table).getByText("Version unknown")).toBeVisible();
  });

  it("reads graded counts on a late canonical page without a membership walk", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const visibleTask = task(2001);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...visibleTask, memberCounts: { runCount: 1, gradedTrialCount: 1 } }], total: 2001, limit: 50, offset: 2000,
    });
    const names = vi.spyOn(datasetApi, "fetchBenchmarkTaskNames");
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[
      visibleTask.id,
      {
        items: [run({ taskId: visibleTask.id })],
        ...NO_RUN_TOTALS, hasMore: false,
        limit: 20,
        offset: 0,
      },
    ]]));
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));

    expect(await screen.findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
    expect(batch).toHaveBeenCalledWith([visibleTask.id], 20, expect.anything(), 0);
    expect(names).not.toHaveBeenCalled();
  });

  it("keeps an expanded row in the batch when it loses its grade count", async () => {
    vi.useFakeTimers();
    const visibleTask = task(1);
    let count = 1;
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async () => ({
      items: [{ ...visibleTask, memberCounts: { runCount: count, gradedTrialCount: count } }], total: 1, limit: 50, offset: 0,
    }));
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async () => new Map([[
      visibleTask.id,
      { items: count ? [run({ taskId: visibleTask.id })] : [], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 },
    ]]));

    renderDetail(APEX_AGENTS_ID);
    await vi.waitFor(() => expect(
      screen.getByRole("button", { name: "Show all graded runs" }),
    ).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
    await vi.waitFor(() => expect(
      screen.getByRole("table", { name: "Graded runs" }),
    ).toBeInTheDocument());

    count = 0;
    await act(async () => vi.advanceTimersByTimeAsync(120_000));
    expect(batch).toHaveBeenCalledTimes(1);
    await act(async () => { emitChange(["user_runs:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });

    await vi.waitFor(() => expect(batch).toHaveBeenCalledTimes(2));
    expect(batch).toHaveBeenLastCalledWith([visibleTask.id], 20, expect.anything(), 0);
    const hide = screen.getByRole("button", { name: "Hide graded trials" });
    fireEvent.click(hide);
    expect(screen.queryByText("graded runs")).not.toBeInTheDocument();
  });

  it("does not fan out individual queries while the batch route is unavailable", async () => {
    const visibleTask = task(1);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...visibleTask, memberCounts: { runCount: 1, gradedTrialCount: 1 } }], total: 1, limit: 50, offset: 0,
    });
    vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(undefined);
    const individual = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [run({ taskId: visibleTask.id })], total: 1, limit: 20, offset: 0,
    });
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));

    expect(await screen.findByText("Graded runs unavailable.")).toBeInTheDocument();
    expect(individual).not.toHaveBeenCalled();
  });

  it("demand-loads Show all graded runs on dataset pages and preserves search filtering", async () => {
    const observed: { target: Element; callback: IntersectionObserverCallback }[] = [];
    vi.stubGlobal("IntersectionObserver", class {
      private readonly callback: IntersectionObserverCallback;
      /** Capture the observer callback without firing automatically. */
      constructor(callback: IntersectionObserverCallback) { this.callback = callback; }
      /** Track each deferred expansion element for manual intersection. */
      observe(target: Element) { observed.push({ target, callback: this.callback }); }
      /** No native observer survives this mock. */
      disconnect() {}
    });
    const first = task(1);
    const second = task(2);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (params) => {
      const items = params?.q === "Task 2"
        ? [{ ...second, memberCounts: { runCount: 1, gradedTrialCount: 1 } }]
        : [
            { ...first, memberCounts: { runCount: 1, gradedTrialCount: 1 } },
            { ...second, memberCounts: { runCount: 1, gradedTrialCount: 1 } },
          ];
      return { items, total: items.length, limit: 50, offset: 0 };
    });
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (taskIds) =>
      new Map(taskIds.map((id) => [id, { items: [run({ taskId: id })], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 }])));
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));
    expect(observed).toHaveLength(2);
    expect(batch).not.toHaveBeenCalled();

    // Filter with Search so only Task 2 stays on screen, then intersect it.
    await user.type(screen.getByLabelText("Search"), "Task 2");
    await waitFor(() => expect(screen.queryByText("Task 1")).not.toBeInTheDocument());
    const target = observed.find((entry) => entry.target.isConnected);
    expect(target).toBeDefined();
    act(() => {
      target!.callback(
        [{ isIntersecting: true, target: target!.target } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      );
    });
    expect(await screen.findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
    expect(batch).toHaveBeenCalledTimes(1);
    expect(batch).toHaveBeenCalledWith([second.id], 20, expect.anything(), 0);
  });

  it("shows configured metadata when strict comparability is unresolved", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      ...corpusPage(0, 1), items: [{ ...task(1), memberCounts: { runCount: 2, gradedTrialCount: 2 } }],
    });
    vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[task(1).id, {
      items: [
        run({
          agent: "claude-code",
          model: "anthropic/claude-sonnet-5",
          reasoningEfforts: ["provider_default"],
          evaluationConfigurations: [],
          evaluationConfigurationUnresolvedCount: 2,
        }),
        run({
          jobId: "mixed",
          agent: "codex + claude-code + agy",
          model: "openai/openrouter/inclusionai/ling-3.0 + anthropic/claude-opus-5 + google/gemini-3",
          evaluationConfigurations: [
            {
              digest: `sha256:${"a".repeat(64)}`,
              modelProvider: "openrouter", modelName: "inclusionai/ling-3.0", modelQuantization: null,
              harness: "codex", harnessVersion: "1.2.3", reasoningEffort: "xhigh",
              agentOptions: {}, judge: { backend: "codex", model: "gpt-5.2", effort: "high", modelQuantization: null },
            },
            {
              digest: `sha256:${"b".repeat(64)}`,
              modelProvider: "anthropic", modelName: "claude-opus-5", modelQuantization: null,
              harness: "claude-code", harnessVersion: "2.0.0", reasoningEffort: "high",
              agentOptions: {}, judge: { backend: "codex", model: "gpt-5.2", effort: "high", modelQuantization: null },
            },
          ],
        }),
      ],
      ...NO_RUN_TOTALS, hasMore: false,
      limit: 20,
      offset: 0,
    }]]));

    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "2 graded trials" }));

    const table = await screen.findByRole("table", { name: "Graded runs" });
    expect(within(table).queryByText("2 unresolved")).not.toBeInTheDocument();
    expect(within(table).getByText("claude-sonnet-5")).toBeInTheDocument();
    expect(within(table).getByText("claude-code")).toBeInTheDocument();
    expect(within(table).getByText("default effort", { selector: "td" })).toBeInTheDocument();
    expect(within(table).queryByRole("columnheader", { name: "Configuration" })).not.toBeInTheDocument();
    expect(within(table).queryByText("Not comparable")).not.toBeInTheDocument();
    expect(within(table).getByText("inclusionai/ling-3.0 + claude-opus-5 + gemini-3")).toBeInTheDocument();
    expect(within(table).queryByText(/openai\/openrouter/)).not.toBeInTheDocument();
    expect(within(table).getByText("codex 1.2.3 + claude-code 2.0.0 + agy")).toBeInTheDocument();
    expect(within(table).getByText("xhigh + high")).toBeInTheDocument();
  });

  it("refreshes counted REST rows and open results on the viewer's run changes without refreshing static queries", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const grades: Run[] = [];
    const detail = vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const corpus = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async () => ({
      ...corpusPage(0, 1), items: [{ ...task(1), memberCounts: { runCount: grades.length, gradedTrialCount: grades.length } }],
    }));
    const membership = vi.spyOn(datasetApi, "fetchBenchmarkTaskNames");
    const results = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async () => new Map([[task(1).id, {
      items: [...grades], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0,
    }]]));
    const mounted = renderDetail(APEX_AGENTS_ID);
    await act(async () => vi.advanceTimersByTimeAsync(10));
    await vi.waitFor(() => expect(screen.getByLabelText("0 graded trials")).toBeInTheDocument());

    grades.push(run());
    await act(async () => vi.advanceTimersByTimeAsync(120_000));
    expect(await screen.findByLabelText("0 graded trials")).toBeInTheDocument();
    await act(async () => { emitChange(["user_runs:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
    await vi.waitFor(() => expect(screen.getByRole("button", { name: "1 graded trial" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "1 graded trial" }));
    await vi.waitFor(() => expect(screen.getByRole("table", { name: "Graded runs" })).toBeInTheDocument());

    grades.push(run({ jobId: "second", reward: 0 }));
    await act(async () => { emitChange(["user_runs:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
    await vi.waitFor(() => expect(screen.getByRole("button", { name: "2 graded trials" })).toBeInTheDocument());
    expect(within(screen.getByRole("table", { name: "Graded runs" })).getAllByRole("row")).toHaveLength(3);
    expect(results).toHaveBeenCalledTimes(2);
    expect(detail).toHaveBeenCalledTimes(1);
    expect(corpus).toHaveBeenCalledTimes(3);
    expect(membership).not.toHaveBeenCalled();
    expect(datasetApi.fetchBenchmarkTaxonomyFacets).toHaveBeenCalledTimes(2);

    mounted.unmount();
    const calls = membership.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(membership).toHaveBeenCalledTimes(calls);
    expect(results).toHaveBeenCalledTimes(2);
  });

  it("retains loaded graded runs when the next page is empty", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...task(1), memberCounts: { runCount: 21, gradedTrialCount: 21 } }], total: 1, limit: 50, offset: 0,
    });
    const load = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (taskIds, _limit, _signal, offset = 0) =>
      new Map(taskIds.map((taskId) => [taskId, {
        items: offset ? [] : [run()], ...NO_RUN_TOTALS, hasMore: offset === 0,
        limit: 20, offset,
      }])),
    );
    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "21 graded trials" }));
    await screen.findByRole("table", { name: "Graded runs" });
    fireEvent.scroll(screen.getByRole("region", { name: /Graded runs for task/ }));
    await waitFor(() => expect(load).toHaveBeenCalledWith(
      [task(1).id], 20, expect.anything(), 20,
    ));
    expect(await screen.findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  });

  it("pages through the corpus and keeps the window honest", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) =>
        (query?.offset ?? 0) === 0 ? corpusPage(0, 1) : corpusPage(50, 2),
    );
    const user = userEvent.setup();

    renderDetail();

    expect(await screen.findByText("Task 1")).toBeInTheDocument();
    expect(corpusPageButton("Previous page")).toBeDisabled();

    await user.click(corpusPageButton("Next page"));

    expect(await screen.findByText("Task 2")).toBeInTheDocument();
    expect(screen.getByText("51–51 of 480")).toBeInTheDocument();
    expect(screen.queryByText("Task 1")).not.toBeInTheDocument();
  });

  it("lets the reader expand a benchmark task page up to 500 rows", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (query) => ({
        ...corpusPage(query?.offset ?? 0, 1),
        limit: query?.limit ?? 50,
      }));
    const user = userEvent.setup();

    renderDetail();
    await screen.findByText("Task 1");
    await user.selectOptions(screen.getByLabelText("per page"), "500");

    await waitFor(() => {
      expect(load.mock.calls.at(-1)?.[0]).toMatchObject({ limit: 500, offset: 0 });
    });
  });

  it("sends search to the server and returns to the first page", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail();
    expect(await screen.findByText("Task 1")).toBeInTheDocument();
    await user.click(corpusPageButton("Next page"));
    await screen.findByText("51–51 of 480");

    await user.type(screen.getByLabelText("Search"), "led");

    await waitFor(() => {
      const last = load.mock.calls.at(-1)?.[0] as CorpusQuery | undefined;
      expect(last).toMatchObject({ q: "led", offset: 0 });
    });
  });

  it("names the provenance gap when the dataset route is absent", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    expect(
      await screen.findByText(`GET /datasets/${APEX_AGENTS_ID}`),
    ).toBeInTheDocument();
    expect(screen.queryByTitle("licence")).not.toBeInTheDocument();
    expect(screen.queryByText("not recorded")).not.toBeInTheDocument();
  });

  it("renders the publication's provenance instead of the gap when it exists", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue({
      id: APEX_AGENTS_ID,
      org: "mercor",
      name: "apex-agents",
      version: "1.0.0",
      taskCount: 480,
      scoredRunCount: 0,
      licenseExpression: "CC-BY-4.0",
      sourceRevision: "abc1234",
      description: "Long-horizon workplace-agent tasks.",
      sourcePublishedAt: "2026-06-18T21:09:53Z",
      derived: false,
      provenance: {
        sourceUpstream: "https://example.invalid/apex",
        sourceRevisionKind: "git_commit",
        sourceRevisionValue: "abc1234",
        sourceDigest: null,
        converterName: "ge-adapter-apex",
        converterVersion: "0.4.0",
        harborVersion: "1.2.3",
        licenseExpression: "CC-BY-4.0",
        licenseSource: "https://example.invalid/licence",
        notices: [],
        createdAt: "2026-08-25T00:00:00Z",
      },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByText("mercor/apex-agents")).toBeInTheDocument();
    expect(screen.getByText("ge-adapter-apex 0.4.0")).toBeInTheDocument();
    expect(screen.queryByText("api gap")).not.toBeInTheDocument();
    expect(screen.getByTitle("licence")).toHaveTextContent("CC-BY-4.0");
    expect(screen.getByText("licence").nextElementSibling).toHaveTextContent(
      "CC-BY-4.0",
    );
    expect(
      screen.getByText("https://example.invalid/licence"),
    ).toBeInTheDocument();
  });

  it("shows the benchmark's own description on a line under the header, not in it (STA-291)", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue({
      ...datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
      description: "Professional tasks across banking, consulting and law.",
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail(APEX_AGENTS_ID);

    const description = await screen.findByText("Professional tasks across banking, consulting and law.");
    expect(description.closest(".workspace-header")).toBeNull();
    const header = document.querySelector(".workspace-header") as HTMLElement;
    expect(header.compareDocumentPosition(description) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("links back to the Library with a button in the header (STA-291)", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail(APEX_AGENTS_ID);

    const back = await screen.findByRole("link", { name: "Back" });
    expect(back).toHaveAttribute("href", "/benchmarks");
    expect(back).toHaveClass("border", "bg-accent-dim");
    expect(back.closest(".workspace-header")).not.toBeNull();
  });

  it("says the licence is not recorded instead of leaving a blank", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByText("harbor")).toBeInTheDocument();
    expect(screen.getByText("licence").nextElementSibling).toHaveTextContent(
      "not recorded",
    );
    expect(screen.queryByText("licence source")).not.toBeInTheDocument();
    expect(screen.queryByTitle("licence")).not.toBeInTheDocument();
    expect(screen.queryByText("UNKNOWN")).not.toBeInTheDocument();
  });

  it("says nothing matched rather than showing an empty table", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [],
      total: 0,
      limit: 50,
      offset: 0,
    });

    renderDetail();

    expect(await screen.findByText("No tasks match this filter.")).toBeInTheDocument();
  });
});

describe("BenchmarkDetail scoping", () => {
  it("scopes the task list to this benchmark's own dataset id", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockResolvedValue(corpusPage(0, 1));

    renderDetail(APEX_AGENTS_ID);
    await screen.findByText("Task 1");

    expect(load.mock.calls[0]?.[0]).toMatchObject({ datasetId: APEX_AGENTS_ID });
  });

  it("leaves the derived corpus row unscoped — it already is the whole corpus", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockResolvedValue(corpusPage(0, 1));

    renderDetail(datasetApi.DERIVED_CORPUS_ID);
    await screen.findByText("Task 1");

    expect(load.mock.calls[0]?.[0]).not.toHaveProperty("datasetId");
  });

  it("asks for this benchmark's own sector tally, not the global one", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    const facets = vi
      .spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets")
      .mockResolvedValue(APEX_SECTORS);

    renderDetail(APEX_AGENTS_ID);
    await screen.findByText("Task 1");

    expect(facets).toHaveBeenCalledWith(
      APEX_AGENTS_ID,
      "domain",
      expect.anything(),
    );
  });

  it("never shows one benchmark's sectors on another benchmark's page", async () => {
    // agencybench-style fixture: a 14-task benchmark whose only sector is
    // Legal. It must not surface apex-agents' "Investment Banking · 37" (a
    // count that belongs to a 480-task benchmark), and its own 14 must never
    // be read as apex-agents' count either.
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1, 14),
    );
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      async (datasetId, field) =>
        field === "category"
          ? { items: [], total: 14, derived: false, truncated: false }
          : datasetId === AGENCY_BENCH_ID
            ? AGENCY_SECTORS
            : APEX_SECTORS,
    );

    renderDetail(AGENCY_BENCH_ID);

    expect(await screen.findByRole("option", { name: "Legal · 14" })).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: /Investment Banking/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: /Management Consulting/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("option", { name: "All domains · 14" })).toBeInTheDocument();
  });

  it("sums a benchmark's own per-sector counts to its own total", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1, 14),
    );
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      async (_datasetId, field) =>
        field === "domain"
          ? AGENCY_SECTORS
          : { items: [], total: 14, derived: false, truncated: false },
    );

    renderDetail(AGENCY_BENCH_ID);

    const chip = await screen.findByRole("option", { name: "Legal · 14" });
    expect(chip).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "All domains · 14" })).toBeInTheDocument();
  });

  it("shows tasks without the sector layer when the benchmark has no sector data", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({
      items: [],
      total: 0,
      derived: true,
      truncated: false,
    });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByText("Task 1")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Domains" })).not.toBeInTheDocument();
  });
});

describe("BenchmarkDetail sectors", () => {
  it("renders independent domain and capability controls that compose", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      async (_datasetId, field) =>
        field === "domain" ? APEX_SECTORS : CATEGORIES,
    );
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail();
    await screen.findByRole("option", { name: "Investment Banking · 37" });
    await user.selectOptions(screen.getByRole("combobox", { name: "Domain" }), "Investment Banking");
    await user.selectOptions(screen.getByRole("combobox", { name: "Capability" }), "Research");

    expect(screen.getByRole("group", { name: "Domains" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Capabilities" })).toBeInTheDocument();
    await waitFor(() => {
      expect(load.mock.calls.at(-1)?.[0]).toMatchObject({
        domain: "Investment Banking",
        category: "Research",
      });
    });
  });

  it("offers every sector and its count in a compact filter", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail();

    expect(
      await screen.findByRole("option", { name: "Investment Banking · 37" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Management Consulting · 29" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "All domains · 480" })).toBeInTheDocument();
  });

  it("sends a chosen sector to the server as the domain filter", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail();
    await screen.findByText("Task 1");
    await user.selectOptions(screen.getByRole("combobox", { name: "Domain" }), "Investment Banking");

    await waitFor(() => {
      const last = load.mock.calls.at(-1)?.[0] as CorpusQuery | undefined;
      expect(last).toMatchObject({ domain: "Investment Banking", offset: 0 });
    });
  });

  it("pre-selects the sector the index linked with", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(datasetApi.DERIVED_CORPUS_ID, "Management Consulting");

    await screen.findByText("Task 1");
    expect(load.mock.calls[0]?.[0]).toMatchObject({
      domain: "Management Consulting",
    });
    expect(screen.getByRole("combobox", { name: "Domain" })).toHaveValue("Management Consulting");
  });

  it("clears the domain filter when all domains is selected", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail(datasetApi.DERIVED_CORPUS_ID, "Investment Banking");
    await screen.findByText("Task 1");

    await user.selectOptions(screen.getByRole("combobox", { name: "Domain" }), "");

    await waitFor(() => {
      const last = load.mock.calls.at(-1)?.[0] as CorpusQuery | undefined;
      expect(last?.domain).toBeUndefined();
    });
  });

  it("narrows each filter's option counts by the other filter, ignores search, and keeps empty selected options at 0", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const facets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      async (_datasetId, field, _signal, filters) => {
        if (field === "category") {
          return filters?.domain === "Law & Public Policy"
            ? { items: [{ value: "Analysis & Reasoning", taskCount: 69 }], total: 79, derived: false, truncated: false }
            : { items: [{ value: "Analysis & Reasoning", taskCount: 73 }], total: 240, derived: false, truncated: false };
        }
        return filters?.category === "Analysis & Reasoning"
          ? {
              items: [
                { value: "Law & Public Policy", taskCount: 69 },
                { value: "Finance & Accounting", taskCount: 4 },
              ],
              total: 73,
              derived: false,
              truncated: false,
            }
          : {
              items: [
                { value: "Finance & Accounting", taskCount: 96 },
                { value: "Law & Public Policy", taskCount: 79 },
              ],
              total: 240,
              derived: false,
              truncated: false,
            };
      },
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) =>
      corpusPage(query?.offset ?? 0, 1),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    expect(await screen.findByRole("option", { name: "Analysis & Reasoning · 73" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "All capabilities · 240" })).toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "Domain" }), "Law & Public Policy");
    expect(await screen.findByRole("option", { name: "Analysis & Reasoning · 69" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "All capabilities · 79" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Finance & Accounting · 96" })).toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "Capability" }), "Analysis & Reasoning");
    expect(await screen.findByRole("option", { name: "Law & Public Policy · 69" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "All domains · 73" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "Analysis & Reasoning · 69" })).toBeInTheDocument();

    const callsBeforeSearch = facets.mock.calls.length;
    await user.type(screen.getByRole("textbox", { name: "Search" }), "needle");
    expect(facets).toHaveBeenCalledTimes(callsBeforeSearch);
  });

  it("keeps a selected filter value visible at count 0 when the other filter leaves no match", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    let resolveFacets: (value: datasetApi.TaxonomyFacets) => void = () => undefined;
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      (fieldDatasetId, field) =>
        field === "domain" && fieldDatasetId === APEX_AGENTS_ID
          ? new Promise((resolve) => { resolveFacets = resolve; })
          : Promise.resolve({ items: [], total: 0, derived: false, truncated: false }),
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(manyTasksPage(0, 0, 0));

    renderDetail(APEX_AGENTS_ID, "Investment Banking");
    await screen.findByText("No tasks match this filter.");
    expect(screen.queryByRole("option", { name: "Investment Banking · 0" })).toBeNull();

    resolveFacets({ items: [], total: 0, derived: false, truncated: false });
    expect(await screen.findByRole("option", { name: "Investment Banking · 0" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Domain" })).toHaveValue("Investment Banking");
  });

  it("shows an unknown count for a selected option missing from held facet data until the narrowed answer settles", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    let resolveDomains: (value: datasetApi.TaxonomyFacets) => void = () => undefined;
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation((_id, field, _signal, filters) => {
      if (field === "category") return Promise.resolve({ items: [{ value: "Analysis & Reasoning", taskCount: 7 }], total: 7, derived: false, truncated: false });
      if (filters?.category) return new Promise((resolve) => { resolveDomains = resolve; });
      return Promise.resolve({ items: [{ value: "Law & Public Policy", taskCount: 7 }], total: 7, derived: false, truncated: false });
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(manyTasksPage(0, 0, 0));
    renderDetail(APEX_AGENTS_ID, "Investment Banking");
    expect(await screen.findByRole("option", { name: "Investment Banking · 0" })).toBeInTheDocument();
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Capability" }), "Analysis & Reasoning");
    expect(screen.getByRole("option", { name: "Investment Banking · —" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Domain" })).toHaveValue("Investment Banking");
    resolveDomains({ items: [], total: 0, derived: false, truncated: false });
    expect(await screen.findByRole("option", { name: "Investment Banking · 0" })).toBeInTheDocument();
  });

  it("hides Select entire benchmark while dataset header is pending under a capability filter instead of showing the narrowed total", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      async (_datasetId, field, _signal, filters) =>
        field === "category"
          ? { items: [{ value: "Analysis & Reasoning", taskCount: 73 }], total: 240, derived: false, truncated: false }
          : filters?.category === "Analysis & Reasoning"
            ? { items: [{ value: "Law & Public Policy", taskCount: 69 }], total: 73, derived: false, truncated: false }
            : { items: [{ value: "Law & Public Policy", taskCount: 79 }], total: 240, derived: false, truncated: false },
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) =>
      query?.category ? corpusPage(0, 1, 73) : corpusPage(0, 1, 240),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    expect(await screen.findByRole("button", { name: "Select entire benchmark (240 tasks)" })).toBeVisible();

    await user.selectOptions(screen.getByRole("combobox", { name: "Capability" }), "Analysis & Reasoning");
    expect(await screen.findByRole("option", { name: "All domains · 73" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();
  });

  it("keeps Select entire benchmark hidden while clearing capability still shows held domain counts", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    let resolveUnfilteredDomains: (value: datasetApi.TaxonomyFacets) => void = () => undefined;
    let domainCalls = 0;
    vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
      async (_datasetId, field, _signal, filters) => {
        if (field === "category") {
          return { items: [{ value: "Analysis & Reasoning", taskCount: 73 }], total: 240, derived: false, truncated: false };
        }
        if (filters?.category === "Analysis & Reasoning") {
          return { items: [{ value: "Law & Public Policy", taskCount: 69 }], total: 73, derived: false, truncated: false };
        }
        domainCalls += 1;
        if (domainCalls === 1) {
          return { items: [{ value: "Law & Public Policy", taskCount: 79 }], total: 240, derived: false, truncated: false };
        }
        return new Promise((resolve) => { resolveUnfilteredDomains = resolve; });
      },
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(async (query) =>
      query?.category ? corpusPage(0, 1, 73) : new Promise(() => undefined),
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.selectOptions(await screen.findByRole("combobox", { name: "Capability" }), "Analysis & Reasoning");
    expect(await screen.findByRole("option", { name: "All domains · 73" })).toBeInTheDocument();

    // Clearing Capability leaves 73 in the placeholder domains read until the unfiltered query settles.
    await user.selectOptions(screen.getByRole("combobox", { name: "Capability" }), "");
    expect(screen.getByRole("option", { name: "All domains · 73" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Select entire benchmark/ })).toBeNull();

    resolveUnfilteredDomains({ items: [{ value: "Law & Public Policy", taskCount: 79 }], total: 240, derived: false, truncated: false });
    expect(await screen.findByRole("button", { name: "Select entire benchmark (240 tasks)" })).toBeVisible();
  });
});

describe("BenchmarkDetail slug", () => {
  it("never doubles the org prefix when name already carries it", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue({
      id: AGENCY_BENCH_ID,
      org: "gair",
      name: "gair/agencybench",
      version: "1.0.0",
      taskCount: 14,
      scoredRunCount: 0,
      licenseExpression: "UNKNOWN",
      sourceRevision: "a45098c",
      description: "Agency benchmark.",
      sourcePublishedAt: null,
      derived: false,
      provenance: {
        sourceUpstream: "urn:ge:harbor-dataset:gair/agencybench",
        sourceRevisionKind: "sha256",
        sourceRevisionValue: "a45098c",
        sourceDigest: null,
        converterName: "ge-harbor-dataset-curate",
        converterVersion: "1.0.0",
        harborVersion: "0.21.0",
        licenseExpression: "UNKNOWN",
        licenseSource: null,
        notices: [],
        createdAt: "2026-08-26T18:54:31.968066Z",
      },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1, 14),
    );

    renderDetail(AGENCY_BENCH_ID);

    expect(await screen.findByText("gair/agencybench")).toBeInTheDocument();
    expect(screen.queryByText("gair/gair/agencybench")).not.toBeInTheDocument();
  });
});

describe("BenchmarkDetail imported-task attribution", () => {
  it("renders no status chip for an imported benchmark task", async () => {
    // The API serves `state: "draft"` on every benchmark_reference row (an
    // ingest default, not a real review state) — status/lifecycle applies
    // only to user-authored work, so this must render nothing rather than a
    // misleading "draft" chip.
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    await screen.findByText("Task 1");
    expect(screen.queryByText("accepted")).not.toBeInTheDocument();
    expect(screen.queryByText("draft")).not.toBeInTheDocument();
  });

  it("links each row through the API's own task_id, not a manifest digest", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    const row = task(1);
    expect(row.id).not.toBe(row.digest);
    expect(
      await screen.findByRole("link", { name: "Open" }),
    ).toHaveAttribute("href", `/tasks/${row.id}`);
  });
});

/**
 * The bench folded in (principal ruling, 2026-08-26), then went live
 * (ruling 6, 2026-08-27): the second tab is "Runs", fed by `GET /runs`
 * scoped to this dataset, and the snapshot "Results" view retired with its
 * leaderboard. The scope is the server's — a client-side filter over one
 * page would disagree with the total printed beside it.
 */
describe("BenchmarkDetail runs tab", () => {
  async function openRuns(datasetId: string) {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );
    renderDetail(datasetId);
    await screen.findByRole("tab", { name: "Runs" });
    await userEvent.click(screen.getByRole("tab", { name: "Runs" }));
  }

  // Code review, PR 577: a tab's own URL update came back as search params, and the
  // view-keyed page remounted, losing the task selection.
  it("keeps the selection when the tab's URL update comes back as props", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(manyTasksPage(0, 3, 3));
    const { rerender } = renderDetail(APEX_AGENTS_ID);
    routerReplace.mockImplementation((href: string) => {
      const url = new URL(href, "http://localhost");
      rerender(
        <BenchmarkDetail
          datasetId={APEX_AGENTS_ID}
          initialView={url.searchParams.get("view") === "runs" ? "runs" : "tasks"}
        />,
      );
    });
    const user = userEvent.setup();

    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.click(screen.getByRole("tab", { name: "Runs" }));
    await user.click(screen.getByRole("tab", { name: "Tasks" }));

    expect(await screen.findByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    routerReplace.mockReset();
  });

  // Code review, PR 577: Runs unmounted the launcher, so a launch in flight lost its
  // lock and its outcome, and a fresh launcher could send a second paid launch.
  it("keeps the launcher mounted across a visit to Runs", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(manyTasksPage(0, 3, 3));
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
    await user.type(screen.getByRole("textbox", { name: "Launcher intent" }), "kept");
    await user.click(screen.getByRole("tab", { name: "Runs" }));
    await user.click(screen.getByRole("tab", { name: "Tasks" }));

    expect(screen.getByRole("textbox", { name: "Launcher intent" })).toHaveValue("kept");
  });

  it("offers Runs where Results used to be", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("tab", { name: "Runs" })).toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: "Results" }),
    ).not.toBeInTheDocument();
  });

  it("offers Leaderboard between Tasks and Runs, in the order the Community page uses", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail(APEX_AGENTS_ID);

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      "Tasks", "Leaderboard", "Runs", "Analyze",
    ]);
  });

  it("leaves Leaderboard out on the derived corpus, which has no board to show", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail(datasetApi.DERIVED_CORPUS_ID);

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getAllByRole("tab").map((tab) => tab.textContent)).toEqual(["Tasks", "Runs", "Analyze"]);
  });

  it("anchors its tab strip for the docs, so a click on any tab follows to the benchmark Tabs guide section", /** The strip is the benchmark-tabs anchor, and each tab names its view. */ async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(tablist).toHaveAttribute("data-docs-target", "benchmark-tabs");
    expect(tablist).toHaveAttribute("tabindex", "-1");
    expect(within(tablist).getByRole("tab", { name: "Analyze" })).toHaveAttribute("data-docs-view", "analyze");
  });

  it("opens its Analyze tab when the docs reader reveals an Analyze section", /** A reveal from another tab selects the Analyze tab. */ async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS_ID}`);

    renderDetail(APEX_AGENTS_ID);
    const analyze = await screen.findByRole("tab", { name: "Analyze" });
    expect(analyze).toHaveAttribute("aria-selected", "false");
    await revealInApp("analyze-cost");

    expect(analyze).toHaveAttribute("aria-selected", "true");
  });

  it("opens the Runs surface directly from a durable receipt URL", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS_ID}?view=runs`);
    renderDetail(APEX_AGENTS_ID, "", "runs");

    expect(await screen.findByRole("tab", { name: "Runs" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(await screen.findByText("No run groups recorded yet.")).toBeVisible();
  });

  it("mounts restored Runs without a catalog Tasks read", /** Model a Runs history entry with a retained Tasks prop. */ () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const tasks = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS_ID}?view=runs`);

    renderDetail(APEX_AGENTS_ID);

    expect(screen.getByRole("tab", { name: "Runs" })).toHaveAttribute("aria-selected", "true");
    expect(tasks).not.toHaveBeenCalled();
    expect(datasetApi.fetchBenchmarkTaxonomyFacets).not.toHaveBeenCalled();
  });

  it("keeps the durable URL synchronized when switching benchmark views", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );
    window.history.replaceState(
      {},
      "",
      `/benchmarks/${APEX_AGENTS_ID}?domain=finance&view=runs&group=receipt-group`,
    );

    routerReplace.mockClear();
    renderDetail(APEX_AGENTS_ID, "finance", "runs");
    await userEvent.click(await screen.findByRole("tab", { name: "Tasks" }));

    expect(`${window.location.pathname}${window.location.search}`).toBe(`/benchmarks/${APEX_AGENTS_ID}?domain=finance`);

    window.history.replaceState(
      {},
      "",
      `/benchmarks/${APEX_AGENTS_ID}?domain=finance`,
    );
    await userEvent.click(screen.getByRole("tab", { name: "Runs" }));
    expect(`${window.location.pathname}${window.location.search}`).toBe(`/benchmarks/${APEX_AGENTS_ID}?domain=finance&view=runs`);
    expect(routerReplace).not.toHaveBeenCalled();
  });

  it("keeps Runs as history without prospective launch controls", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);

    await openRuns(APEX_AGENTS_ID);

    expect(screen.queryByRole("region", { name: "Launch benchmark" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Launch run group" })).toBeNull();
    expect(await screen.findByText("No run groups recorded yet.")).toBeVisible();
  });

  it("asks the server for this benchmark's own runs, both surfaces", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);

    await openRuns(APEX_AGENTS_ID);

    await waitFor(() => expect(runsApi.fetchRuns).toHaveBeenCalled());
    expect(runsApi.fetchRuns).toHaveBeenCalledWith(
      expect.objectContaining({ dataset: APEX_AGENTS_ID, grouped: false }),
      expect.anything(),
    );
    expect(runsApi.fetchActiveRuns).toHaveBeenCalledWith(
      expect.objectContaining({ dataset: APEX_AGENTS_ID, grouped: false }),
      expect.anything(),
    );
    expect(runGroupsApi.fetchRunGroups).toHaveBeenCalledWith(
      { kind: "dataset", id: APEX_AGENTS_ID },
      { limit: 50, offset: 0 },
      expect.anything(),
    );
  });

  it("renders a repeated launch once as a durable run group", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.mocked(runGroupsApi.fetchRunGroups).mockResolvedValue({
      items: [
        {
          groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
          datasetId: APEX_AGENTS_ID,
          customBenchmarkId: null,
          datasetManifestDigest: `sha256:${"a".repeat(64)}`,
          taskSetDigest: `sha256:${"b".repeat(64)}`,
          comparisonFingerprint: null,
          comparisonId: null,
          selectedTaskCount: 3,
          totalTaskCount: 5,
          targetCount: 1,
          nAttempts: 4,
          plannedTrialCount: 12,
          submittedBy: "dev-contributor",
          createdAt: "2026-08-31T15:00:00Z",
          environment: "docker",
          trialDataVisible: true,
          targets: [{ harness: "grok-build", modelName: "openrouter/acme/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
          children: [],
          progress: {
            queuedCount: 2,
            runningCount: 0,
            placingCount: 0,
            acquiringCapacityCount: 0,
            bootingCount: 0,
            gradingCount: 0,
            agentPlacingCount: 0,
            agentAcquiringCapacityCount: 0,
            agentBootingCount: 0,
            agentRunningCount: 0,
            graderPlacingCount: 0,
            graderAcquiringCapacityCount: 0,
            graderBootingCount: 0,
            graderRunningCount: 0,
            terminalCount: 1,
            succeededCount: 1,
            failedCount: 0,
            cancelledCount: 0,
          },
          attempts: {
            completeCount: 1,
            scoredCount: 1,
            voidCount: 0,
            unscoredCount: 0,
            failedCount: 0,
            noAnswerCount: 0,
            refusalCount: 0,
            totalCount: 12,
          },
          elapsedSeconds: null,
          costUsd: null,
          harborAggregates: [],
          quotaPaced: null,
          stockout: null,
        },
      ],
      total: 1,
      limit: 50,
      offset: 0,
    });

    await openRuns(APEX_AGENTS_ID);

    expect(await screen.findByText("4 rounds · pass@4 enabled")).toBeInTheDocument();
    expect(screen.getByText("1 of 3 tasks terminal")).toBeInTheDocument();
  });

  it("renders live rows rather than the bundled trial snapshot", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [run()],
      total: 1,
      limit: 50,
      offset: 0,
    });

    await openRuns(APEX_AGENTS_ID);

    expect(await screen.findByText("apex-agents/apex-1")).toBeInTheDocument();
    // The snapshot's task names are the tell that the old view is gone.
    expect(
      screen.queryByText("apex-agents/world131-ib-05"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("No runs recorded yet.")).not.toBeInTheDocument();
  });

  it("says the filter matched nothing rather than inventing rows", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);

    await openRuns(AGENCY_BENCH_ID);

    expect(
      await screen.findByText("No runs match this filter."),
    ).toBeInTheDocument();
  });

  it("names the endpoint while the runs router is undeployed", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(undefined);
    vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(undefined);

    await openRuns(APEX_AGENTS_ID);

    expect(await screen.findByText("GET /runs")).toBeInTheDocument();
    expect(screen.getByText("GET /runs/active")).toBeInTheDocument();
  });

  /**
   * Provenance is a fact about the publication, not about either view of it.
   * It briefly sat inside the Tasks branch, which hid the licence, upstream,
   * converter, and Harbor version from anyone reading the runs.
   */
  it("keeps the publication's provenance visible on both tabs", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    // Present on Tasks, the default view.
    expect(await screen.findByText("harbor")).toBeInTheDocument();
    expect(screen.getByText("0.21.0")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Runs" }));

    expect(screen.getByText("harbor")).toBeInTheDocument();
    expect(screen.getByText("0.21.0")).toBeInTheDocument();
    expect(
      screen.getByText("urn:ge:harbor-dataset:apex-agents/apex-agents"),
    ).toBeInTheDocument();
  });

  it("keeps the task list one click away, not replaced", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );

    await openRuns(APEX_AGENTS_ID);
    expect(
      screen.queryByRole("table", { name: "Benchmark tasks" }),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Tasks" }));
    expect(
      await screen.findByRole("table", { name: "Benchmark tasks" }),
    ).toBeInTheDocument();
  });

  it("reports a failed derived membership walk with its alert", /** The derived corpus has no page-counts route; its names read is the counts source. */ async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockRejectedValue(new Error("derived counts unavailable"));

    renderDetail(datasetApi.DERIVED_CORPUS_ID);

    expect(await screen.findByRole("alert")).toHaveTextContent("derived counts unavailable");
  });

  it("passes the derived corpus sentinel to the membership walk", /** `/benchmarks/benchmark` is the corpus, not an empty dataset id. */ async () => {
    const names = vi.spyOn(datasetApi, "fetchBenchmarkTaskNames");
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail(datasetApi.DERIVED_CORPUS_ID);

    expect(await screen.findByRole("table", { name: "Benchmark tasks" })).toBeInTheDocument();
    expect(names).toHaveBeenCalledWith(datasetApi.DERIVED_CORPUS_ID, expect.anything());
  });

  it("shows an empty replica page without waiting for counts", /** An empty filtered page is a complete answer. */ async () => {
    vi.mocked(useZeroCanonicalMemberPage).mockReturnValue({ items: [], total: 0, next: null });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByText("No tasks match this filter.")).toBeInTheDocument();
  });

  /** Build one Zero canonical member fixture row with default stored counts and readiness. */
  const canonicalMemberRow = (
    src: ReturnType<typeof task>,
    ordinal: number,
    extra: Partial<Pick<ZeroCanonicalMember, "forkedFromDigest" | "signedInRunCount" | "signedInGradedTrialCount" | "runReadiness" | "viewerCounts">> = {},
  ): ZeroCanonicalMember => ({
    datasetId: APEX_AGENTS_ID, ordinal, taskId: src.id, taskDigest: src.digest,
    org: src.org, name: src.name, title: src.title, domain: src.domain,
    category: src.category, difficulty: src.difficulty, tags: [...src.tags],
    appSlugs: [...src.appSlugs], primaryDomainKey: src.primaryDomainKey ?? null,
    primaryCapabilityKey: src.primaryCapabilityKey ?? null, visibility: src.visibility ?? "benchmark",
    provenance: src.provenance, state: src.state, version: src.version, digest: src.digest,
    forkedFromDigest: null, createdAt: Date.parse(src.createdAt), searchText: src.title,
    signedInRunCount: 0, signedInGradedTrialCount: 0,
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    viewerCounts: [],
    ...extra,
  });

  it("renders stored Zero counts and readiness with zero counts endpoint requests", /** Stored Zero member counts and viewer overrides feed the table and blocked state without calling `/tasks/counts`. */ async () => {
    const first = task(1);
    const second = task(2);
    const third = task(3);
    vi.mocked(useZeroCanonicalMemberPage).mockReturnValue({
      items: [
        canonicalMemberRow(first, 0, {
          signedInRunCount: 1, signedInGradedTrialCount: 2,
          runReadiness: { runnable: false, admission: "blocked", reason: "image unavailable" },
          viewerCounts: [{ key: `user:${identityStore.PRESETS.contributor.userId}`, runCount: 3, gradedTrialCount: 5 }],
        }),
        canonicalMemberRow(second, 1, {
          signedInRunCount: 2, signedInGradedTrialCount: 4,
          viewerCounts: [{ key: "audience:evidence", runCount: 6, gradedTrialCount: 7 }],
        }),
        canonicalMemberRow(third, 2, { signedInRunCount: 1, signedInGradedTrialCount: 1 }),
      ],
      total: 3, next: null,
    });
    const fallback = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("button", { name: "5 graded trials" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "7 graded trials" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 graded trial" })).toBeInTheDocument();
    expect(await screen.findByText(/image unavailable/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: `Select ${first.title}` })).not.toBeChecked();
    expect(fallback).not.toHaveBeenCalled();
  });

  it("uses the counted GET when stored Zero readiness is absent", async () => {
    const first = task(1);
    vi.mocked(useZeroCanonicalMemberPage).mockReturnValue({
      items: [canonicalMemberRow(first, 0, { signedInRunCount: 1, signedInGradedTrialCount: 2, runReadiness: undefined })],
      total: 1, next: null,
    });
    const fallback = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...first, memberCounts: { runCount: 3, gradedTrialCount: 5 },
        runReadiness: { runnable: false, admission: "blocked", reason: "image unavailable" } }],
      total: 1, limit: 50, offset: 0,
    });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("button", { name: "5 graded trials" })).toBeInTheDocument();
    expect(await screen.findByText(/image unavailable/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: `Select ${first.title}` })).not.toBeChecked();
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith(expect.objectContaining({ datasetId: APEX_AGENTS_ID, includeMemberCounts: true }), expect.anything());
  });

  it("uses exact counted GET when stored Zero counts are absent", async () => {
    const first = task(1);
    vi.mocked(useZeroCanonicalMemberPage).mockReturnValue({
      items: [canonicalMemberRow(first, 0, { signedInRunCount: undefined, signedInGradedTrialCount: undefined })],
      total: 1, next: null,
    });
    const fallback = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...first, memberCounts: { runCount: 3, gradedTrialCount: 5 } }], total: 1, limit: 50, offset: 0,
    });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("button", { name: "5 graded trials" })).toBeInTheDocument();
    expect(fallback).toHaveBeenCalledTimes(1);
  });

  it("renders a complete stored fork's origin and counts without a REST page read", async () => {
    const fork = task(1);
    vi.mocked(useZeroCanonicalMemberPage).mockReturnValue({
      items: [{ ...canonicalMemberRow(fork, 0, { forkedFromDigest: "sha256:" + "f".repeat(64), signedInRunCount: 1, signedInGradedTrialCount: 2 }),
        forkFacts: { ready: true, sourceBenchmark: "org/published", viewerOrigins: [{ viewerId: identityStore.PRESETS.contributor.userId,
          origin: { version: 1, latest_version: 3, can_update: true } }] } }],
      total: 1, next: null,
    });
    const fallback = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("button", { name: "2 graded trials" })).toBeInTheDocument();
    expect(await screen.findByText(/behind origin v1/)).toBeInTheDocument();
    expect(fallback).not.toHaveBeenCalled();
  });

  it("reports a failed counted GET on the task list", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockRejectedValue(new Error("membership unavailable"));

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "membership unavailable",
    );
  });
});

/** The Tasks view of the Apex benchmark in a fresh query client, as each mark row opens it. */
function tasksPage() {
  installFakeEventSource();
  vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (
    <LiveQueryProvider client={client}>
      <BenchmarkDetail datasetId={APEX_AGENTS_ID} initialDomain="" initialView="tasks" />
    </LiveQueryProvider>
  );
  return { client, ui };
}

/** A tasks page of these tasks, as the corpus read returns it. */
const tasksOf = (items: ReturnType<typeof task>[]): CorpusTaskPage => ({ items, total: items.length, limit: 50, offset: 0 });

/** How each row of the mark table is arranged: the tasks read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "tasks pending": async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockReturnValue(new Promise(() => undefined));
    render(tasksPage().ui);
    await screen.findByText("loading…");
  },
  "tasks read failed": async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockRejectedValue(new Error("tasks unavailable"));
    render(tasksPage().ui);
    await screen.findByText("tasks unavailable");
  },
  "tasks cached with a retained failure": async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockResolvedValueOnce(tasksOf([task(1)]))
      .mockRejectedValue(new Error("tasks unavailable"));
    const { client, ui } = tasksPage();
    await openWithRetainedFailure({
      ui,
      client,
      key: ["corpus-tasks"],
      url: `/benchmarks/${APEX_AGENTS_ID}`,
      loaded: () => screen.findByRole("checkbox", { name: "Select Task 1" }),
      failed: () => screen.findByText("tasks unavailable"),
    });
  },
  "no tasks match": async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(tasksOf([]));
    render(tasksPage().ui);
    await screen.findByText("No tasks match this filter.");
  },
  "tasks read": async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(tasksOf([task(1)]));
    render(tasksPage().ui);
    await screen.findByRole("checkbox", { name: "Select Task 1" });
  },
};

it("has an arrangement for every benchmark-detail row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("benchmark-detail").map((row) => row.state).sort());
});

it.each(markCases("benchmark-detail"))("sends $marks Tasks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/${APEX_AGENTS_ID}`);
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

/** The leaderboard the Library card used to open inline is this tab (STA-290). */
describe("BenchmarkDetail leaderboard tab", () => {
  /** Serve an empty completed-rounds page, so the leaderboard's own empty-state text shows once it mounts. */
  function serveEmptyLeaderboard() {
    const page: datasetApi.DatasetLeaderboardPage = {
      total: 0, limit: 500, offset: 0, taskCount: 480, items: [],
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
    };
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: null, settings_ids: {} });
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(page);
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page);
  }

  it("opens on the leaderboard when the page is loaded with ?view=leaderboard", async () => {
    serveEmptyLeaderboard();
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS_ID}?view=leaderboard`);

    renderDetail(APEX_AGENTS_ID, "", "leaderboard");

    expect(await screen.findByRole("tab", { name: "Leaderboard" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeVisible();
  });

  it("switches from Runs to the leaderboard, putting view=leaderboard in the URL and dropping the run group", async () => {
    serveEmptyLeaderboard();
    window.history.replaceState({}, "", `/benchmarks/${APEX_AGENTS_ID}?view=runs&group=receipt-group`);

    renderDetail(APEX_AGENTS_ID, "", "runs");
    await userEvent.click(await screen.findByRole("tab", { name: "Leaderboard" }));

    expect(`${window.location.pathname}${window.location.search}`).toBe(`/benchmarks/${APEX_AGENTS_ID}?view=leaderboard`);
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeVisible();
  });
});

it("opens the export drawer from the public benchmark menu", async (context) => {
  context.onTestFinished(installTestDialog());
  vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
    datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
  );
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
  renderDetail(APEX_AGENTS_ID);
  fireEvent.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Export training data…" }));
  expect(screen.getByRole("combobox", { name: "Tasks" })).toHaveDisplayValue(/Entire benchmark/);
  expect(screen.getByRole("button", { name: "Preview dataset" })).toBeDisabled();
});
