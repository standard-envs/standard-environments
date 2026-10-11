import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  CorpusQuery,
  CorpusTask,
  CorpusTaskPage,
  TaxonomyFacets,
} from "@/data/dataset-client";
import { formatViewerTimestamp } from "@/lib/utils";
import * as datasetApi from "@/data/dataset-client";
import { qualifiedTaskName } from "@/data/dataset-client";
import type { RunGroupPage } from "@/data/run-groups-client";
import * as runGroupsApi from "@/data/run-groups-client";
import type { Run, RunPage } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";

import { BenchmarkDetail } from "./benchmark-detail";

/* The Runs tab's table routes a clicked row, so the App Router has to exist. */
const routerPush = vi.hoisted(() => vi.fn());
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: routerReplace }),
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

const APEX_AGENTS_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const AGENCY_BENCH_ID = "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22";

const APEX_SECTORS: TaxonomyFacets = {
  items: [
    { value: "Investment Banking", taskCount: 37 },
    { value: "Management Consulting", taskCount: 29 },
  ],
  total: 480,
  derived: false,
  truncated: false,
};

const AGENCY_SECTORS: TaxonomyFacets = {
  items: [{ value: "Legal", taskCount: 14 }],
  total: 14,
  derived: true,
  truncated: false,
};

const CATEGORIES: TaxonomyFacets = {
  items: [{ value: "Research", taskCount: 12 }],
  total: 480,
  derived: false,
  truncated: false,
};

function renderDetail(
  datasetId = datasetApi.DERIVED_CORPUS_ID,
  initialDomain = "",
  initialView: "tasks" | "runs" = "tasks",
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    client,
    ...render(
      <BenchmarkDetail
        datasetId={datasetId}
        initialDomain={initialDomain}
        initialView={initialView}
      />,
      { wrapper: Wrapper },
    ),
  };
}

function corpusPageButton(name: "Next page" | "Previous page") {
  return within(
    screen.getByRole("navigation", { name: "Corpus pages" }),
  ).getByRole("button", { name });
}

// Selection controls have no named container; narrow by native button text
// before checking semantics, avoiding accessible names for every row action.
function selectionButton(name: string) {
  const button = screen.getByText(name, { selector: "button" });
  expect(button).toHaveRole("button");
  expect(button).toHaveAccessibleName(name);
  expect(button).toBeVisible();
  return button;
}

/** Scope runs by dataset identity; task org can differ from publication org. */
function task(index: number, org = "apex-agents"): CorpusTask {
  return {
    id: `0000000${index}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org,
    name: `apex-${index}`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: "hard",
    state: "accepted",
    version: 1,
    digest: `sha256:${String(index).repeat(64).slice(0, 64)}`,
    tags: ["ledger"],
    appSlugs: ["sheets"],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "benchmark_reference",
  };
}

function corpusPage(offset: number, index: number, total = 480): CorpusTaskPage {
  return { items: [task(index)], total, limit: 50, offset };
}

/** A page of `count` sequential tasks starting at `offset + 1` (ticket 172:
 * proves the header checkbox never reaches past the rendered page). */
function manyTasksPage(
  offset: number,
  count: number,
  total: number,
  limit = 50,
): CorpusTaskPage {
  const items = Array.from({ length: count }, (_unused, i) => task(offset + i + 1));
  return { items, total, limit, offset };
}

const EMPTY_RUN_PAGE: RunPage = { items: [], total: 0, limit: 50, offset: 0 };
const EMPTY_GROUP_PAGE: RunGroupPage = {
  items: [],
  total: 0,
  limit: 50,
  offset: 0,
};

function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: "00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    taskName: "apex-1",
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

function datasetDetail(
  id: string,
  org: string,
  name: string,
): datasetApi.DatasetDetail {
  return {
    id,
    org,
    name,
    version: "1.0.0",
    taskCount: 14,
    scoredRunCount: 0,
    licenseExpression: "UNKNOWN",
    sourceRevision: "a45098c",
    description: `${name} benchmark.`,
    sourcePublishedAt: "2026-06-18T21:09:53Z",
    derived: false,
    provenance: {
      sourceUpstream: `urn:ge:harbor-dataset:${name}`,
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
  };
}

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
});

describe("BenchmarkDetail", () => {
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
            canTrust: true,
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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
    await user.click(
      await screen.findByRole("checkbox", { name: "Select all tasks on this page" }),
    );
    expect(screen.getByText("50 of 480 tasks selected")).toBeVisible();

    await user.selectOptions(screen.getByLabelText("per page"), "100");
    await screen.findByRole("checkbox", { name: "Select Task 51" });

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
      runReadiness: { runnable: false, admission: "needs_trust", reason: "Needs a trust receipt.", canTrust: true },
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

  it("links each row to the read-only inspector and to the workbench for a run", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail();

    expect(await screen.findByRole("link", { name: "Inspect" })).toHaveAttribute(
      "href",
      "/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3/inspect",
    );
    expect(screen.getByRole("link", { name: "Run" })).toHaveAttribute(
      "href",
      "/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    );
  });

  it("shows individual graded runs with zero grades, metadata, and exact links", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...task(1), name: "world131-ib-05" }],
      total: 1,
      limit: 50,
      offset: 0,
    });
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      ids: new Set<string>(),
      names: new Set(["apex-agents/world131-ib-05"]),
      runCounts: new Map([["apex-agents/world131-ib-05", 2]]),
      truncated: false,
    });
    vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) =>
      query?.taskId
        ? {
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
              }),
            ],
            total: 2,
            limit: 50,
            offset: 0,
          }
        : EMPTY_RUN_PAGE,
    );
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "2 graded runs" }));

    const table = await screen.findByRole("table", { name: "Completed graded runs" });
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
    expect(within(table).getByRole("columnheader", { name: "Runtime" })).toBeInTheDocument();
    expect(within(table).getByText("openai/gpt-5.5 · fp8")).toBeInTheDocument();
    expect(within(table).getByText("codex 1.2.3")).toBeInTheDocument();
    expect(within(table).getByText("xhigh")).toBeInTheDocument();
    const rows = within(table).getAllByRole("row");
    expect(within(rows[1]).getByText("2m 37s")).toBeInTheDocument();
    expect(within(rows[2]).getAllByRole("cell")[1]).toHaveTextContent("—");
    expect(screen.queryByText("recent activity")).not.toBeInTheDocument();
    expect(screen.queryByText("leaderboard")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next graded runs" })).toBeDisabled();
    expect(runsApi.fetchRuns).toHaveBeenCalledWith(
      expect.objectContaining({
        taskId: "00000001-ccea-4887-b7f7-d8e53cd0d2f3",
        gradedOnly: true,
        offset: 0,
        limit: 20,
      }),
      expect.anything(),
    );
  });

  it("keeps show-all graded runs beside the table while tasks are selected", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const tasks = [task(1), task(2)];
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: tasks, total: 2, limit: 50, offset: 0,
    });
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      ids: new Set<string>(),
      names: new Set(tasks.map(qualifiedTaskName)),
      runCounts: new Map(tasks.map((item) => [qualifiedTaskName(item), 1])),
      truncated: false,
    });
    const pages = new Map(tasks.map((item) => [
      item.id,
      { items: [run({ taskId: item.id })], hasMore: item.id === tasks[0].id, limit: 5, offset: 0 },
    ]));
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(pages);
    const individual = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [run({ jobId: "older", taskId: tasks[0].id })],
      total: 21,
      limit: 20,
      offset: 20,
    });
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

    expect(await screen.findAllByRole("table", { name: "Completed graded runs" })).toHaveLength(2);
    expect(batch).toHaveBeenCalledTimes(1);
    expect(batch).toHaveBeenCalledWith(tasks.map((item) => item.id), 5, expect.anything());
    expect(individual).not.toHaveBeenCalled();
    expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: /Select entire benchmark/ })).toBeInTheDocument();

    await user.click(screen.getAllByRole("button", { name: "Next graded runs" })[0]);
    await vi.waitFor(() => expect(individual).toHaveBeenCalledWith(
      expect.objectContaining({ taskId: tasks[0].id, offset: 5 }),
      expect.anything(),
    ));
    expect(batch).toHaveBeenCalledTimes(1);
    await user.click(screen.getAllByRole("button", { name: "Previous graded runs" })[0]);
    expect(await screen.findByText("1–1+ graded runs")).toBeInTheDocument();
  });

  it("checks visible tasks omitted from a truncated run-count walk", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const visibleTask = task(2001);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [visibleTask], total: 2001, limit: 50, offset: 2000,
    });
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      ids: new Set<string>(),
      names: new Set<string>(),
      runCounts: new Map<string, number>(),
      truncated: true,
    });
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[
      visibleTask.id,
      {
        items: [run({ taskId: visibleTask.id })],
        hasMore: false,
        limit: 5,
        offset: 0,
      },
    ]]));
    const user = userEvent.setup();

    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));

    expect(await screen.findByRole("table", { name: "Completed graded runs" })).toBeInTheDocument();
    expect(batch).toHaveBeenCalledWith([visibleTask.id], 5, expect.anything());
  });

  it("falls back to the task query when an expanded batch row loses its grade count", async () => {
    vi.useFakeTimers();
    const visibleTask = task(1);
    let count = 1;
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [visibleTask], total: 1, limit: 50, offset: 0,
    });
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockImplementation(async () => ({
      ids: new Set<string>(),
      names: new Set([qualifiedTaskName(visibleTask)]),
      runCounts: new Map([[qualifiedTaskName(visibleTask), count]]),
      truncated: false,
    }));
    vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[
      visibleTask.id,
      { items: [run({ taskId: visibleTask.id })], hasMore: false, limit: 5, offset: 0 },
    ]]));
    const individual = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [], total: 0, limit: 20, offset: 0,
    });

    renderDetail(APEX_AGENTS_ID);
    await vi.waitFor(() => expect(
      screen.getByRole("button", { name: "Show all graded runs" }),
    ).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Show all graded runs" }));
    await vi.waitFor(() => expect(
      screen.getByRole("table", { name: "Completed graded runs" }),
    ).toBeInTheDocument());

    count = 0;
    await act(async () => vi.advanceTimersByTimeAsync(30_100));

    await vi.waitFor(() => expect(individual).toHaveBeenCalledWith(
      expect.objectContaining({ taskId: visibleTask.id, offset: 0 }),
      expect.anything(),
    ));
    const hide = screen.getByRole("button", { name: "Hide graded runs" });
    fireEvent.click(hide);
    expect(screen.queryByText("completed graded runs")).not.toBeInTheDocument();
  });

  it("does not fan out individual queries while the batch route is unavailable", async () => {
    const visibleTask = task(1);
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [visibleTask], total: 1, limit: 50, offset: 0,
    });
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      ids: new Set<string>(),
      names: new Set([qualifiedTaskName(visibleTask)]),
      runCounts: new Map([[qualifiedTaskName(visibleTask), 1]]),
      truncated: false,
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

  it("shows configured metadata when strict comparability is unresolved", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      ids: new Set<string>(), names: new Set([qualifiedTaskName(task(1))]),
      runCounts: new Map([[qualifiedTaskName(task(1)), 2]]), truncated: false,
    });
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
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
      total: 2,
      limit: 20,
      offset: 0,
    });

    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "2 graded runs" }));

    const table = await screen.findByRole("table", { name: "Completed graded runs" });
    expect(within(table).queryByText("2 unresolved")).not.toBeInTheDocument();
    expect(within(table).getByText("anthropic/claude-sonnet-5")).toBeInTheDocument();
    expect(within(table).getByText("claude-code")).toBeInTheDocument();
    expect(within(table).getByText("provider default")).toBeInTheDocument();
    expect(
      within(table).getByText("Not comparable", { selector: "span" }),
    ).toHaveAttribute(
      "aria-label",
      "Evaluation configuration unresolved; not comparable",
    );
    expect(within(table).getByText("openrouter/inclusionai/ling-3.0 + anthropic/claude-opus-5 + google/gemini-3")).toBeInTheDocument();
    expect(within(table).queryByText(/openai\/openrouter/)).not.toBeInTheDocument();
    expect(within(table).getByText("codex 1.2.3 + claude-code 2.0.0 + agy")).toBeInTheDocument();
    expect(within(table).getByText("xhigh + high")).toBeInTheDocument();
  });

  it("refreshes zero grade counts and open results without refreshing static queries", async () => {
    vi.useFakeTimers();
    const grades: Run[] = [];
    const detail = vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const corpus = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    const membership = vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockImplementation(async () => ({
      ids: new Set<string>(), names: new Set([qualifiedTaskName(task(1))]),
      runCounts: new Map([[qualifiedTaskName(task(1)), grades.length]]), truncated: false,
    }));
    const results = vi.spyOn(runsApi, "fetchRuns").mockImplementation(async () => ({
      items: [...grades], total: grades.length, limit: 20, offset: 0,
    }));
    const mounted = renderDetail(APEX_AGENTS_ID);
    await vi.waitFor(() => expect(screen.getByText("0 graded runs")).toBeInTheDocument());

    grades.push(run());
    await act(async () => vi.advanceTimersByTimeAsync(30_100));
    await vi.waitFor(() => expect(screen.getByRole("button", { name: "1 graded run" })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "1 graded run" }));
    await vi.waitFor(() => expect(screen.getByRole("table", { name: "Completed graded runs" })).toBeInTheDocument());

    grades.push(run({ jobId: "second", reward: 0 }));
    await act(async () => vi.advanceTimersByTimeAsync(30_100));
    await vi.waitFor(() => expect(screen.getByRole("button", { name: "2 graded runs" })).toBeInTheDocument());
    expect(within(screen.getByRole("table", { name: "Completed graded runs" })).getAllByRole("row")).toHaveLength(3);
    expect(results).toHaveBeenCalledTimes(2);
    expect(detail).toHaveBeenCalledTimes(1);
    expect(corpus).toHaveBeenCalledTimes(1);
    expect(datasetApi.fetchBenchmarkTaxonomyFacets).toHaveBeenCalledTimes(2);

    mounted.unmount();
    const calls = membership.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(membership).toHaveBeenCalledTimes(calls);
    expect(results).toHaveBeenCalledTimes(2);
  });

  it("pages older graded runs and can return from an empty page", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)], total: 1, limit: 50, offset: 0,
    });
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      ids: new Set<string>(), names: new Set([qualifiedTaskName(task(1))]),
      runCounts: new Map([[qualifiedTaskName(task(1)), 21]]), truncated: false,
    });
    const load = vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => ({
      items: query?.offset ? [] : [run()], total: query?.offset ? 20 : 21,
      limit: 20, offset: query?.offset ?? 0,
    }));
    const user = userEvent.setup();
    renderDetail(APEX_AGENTS_ID);
    await user.click(await screen.findByRole("button", { name: "21 graded runs" }));
    await screen.findByRole("table", { name: "Completed graded runs" });
    await user.click(screen.getByRole("button", { name: "Next graded runs" }));
    expect(await screen.findByText("No completed graded runs on this page.")).toBeInTheDocument();
    expect(load).toHaveBeenCalledWith(expect.objectContaining({
      offset: 20, limit: 20, gradedOnly: true,
    }), expect.anything());
    await user.click(screen.getByRole("button", { name: "Previous graded runs" }));
    expect(await screen.findByRole("table", { name: "Completed graded runs" })).toBeInTheDocument();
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
      await screen.findByRole("link", { name: "Inspect" }),
    ).toHaveAttribute("href", `/tasks/${row.id}/inspect`);
    expect(screen.getByRole("link", { name: "Run" })).toHaveAttribute(
      "href",
      `/tasks/${row.id}`,
    );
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

  it("opens the Runs surface directly from a durable receipt URL", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID, "", "runs");

    expect(await screen.findByRole("tab", { name: "Runs" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(await screen.findByText("No run groups recorded yet.")).toBeVisible();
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

    renderDetail(APEX_AGENTS_ID, "finance", "runs");
    await userEvent.click(await screen.findByRole("tab", { name: "Tasks" }));

    expect(routerReplace).toHaveBeenLastCalledWith(
      `/benchmarks/${APEX_AGENTS_ID}?domain=finance`,
      { scroll: false },
    );

    window.history.replaceState(
      {},
      "",
      `/benchmarks/${APEX_AGENTS_ID}?domain=finance`,
    );
    await userEvent.click(screen.getByRole("tab", { name: "Runs" }));
    expect(routerReplace).toHaveBeenLastCalledWith(
      `/benchmarks/${APEX_AGENTS_ID}?domain=finance&view=runs`,
      { scroll: false },
    );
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

  /**
   * The membership walk survives the tab it was written for: it scopes the
   * per-task run counts on the Tasks view. A failed walk is reported there
   * rather than silently drawing every count as a dash.
   */
  it("reports a failed membership walk on the task list", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockRejectedValue(
      new Error("membership unavailable"),
    );

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "membership unavailable",
    );
  });
});
