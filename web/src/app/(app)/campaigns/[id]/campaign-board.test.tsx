import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect, useRef, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CampaignTaskGrid, sameTile } from "@/components/campaign-board/task-grid";
import * as campaignsApi from "@/data/campaigns-client";
import type { Campaign, CampaignComparisonRow, CampaignTask } from "@/data/campaigns-client";
import { campaignKeys } from "@/data/campaigns-hooks";
import { ApiRequestError } from "@/data/client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

import { CampaignBoard } from "./campaign-board";

const ID = "11111111-1111-4111-8111-111111111111";
const JOB = "55555555-5555-4555-8555-555555555555";
const TRIAL = "66666666-6666-4666-8666-666666666666";
const ME = "my-ref";
const RUN = { agents: ["codex"], nAttempts: 1, sandbox: "docker" };

const push = vi.hoisted(() => vi.fn());
const zero = vi.hoisted(() => ({
  client: {} as object | undefined,
  campaign: undefined as unknown,
  tiles: undefined as unknown,
  comparison: undefined as unknown,
  connected: true,
  groups: undefined as unknown,
  saving: undefined as Promise<void> | undefined,
}));
const groupLists = vi.hoisted(() => vi.fn());
const plainLists = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => zero.client,
  useZeroCampaign: () => zero.campaign,
  useZeroCampaignTasks: () => zero.tiles,
  useZeroCampaignComparison: () => zero.comparison,
  useZeroConnected: () => zero.connected,
  useZeroOwnRunGroupList: (source: unknown, enabled: boolean) => {
    groupLists(source, enabled);
    return enabled ? zero.groups : undefined;
  },
  useZeroRunGroupList: (source: unknown, enabled: boolean) => plainLists(source, enabled),
}));
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  /** Like the real launcher: report the start, await the model save, then submit unless the selection moved. */
  BenchmarkRunLauncher: ({ campaign, selectedTaskCount, totalTaskCount, resultKey, onLaunchingChange }: { campaign: { action: string; notice: ReactNode; submit: (run: unknown, key: string) => Promise<void> }; selectedTaskCount: number; totalTaskCount: number; resultKey: string; onLaunchingChange: (launching: boolean) => void }) => {
    const current = useRef(resultKey);
    /** Track the key this launcher was last rendered with. */
    useEffect(() => {
      current.current = resultKey;
    });
    return (
      <div>
        <p>launching {selectedTaskCount} of {totalTaskCount}</p>
        <p>{campaign.notice}</p>
        <button
          type="button"
          onClick={() => {
            const launchedFor = resultKey;
            onLaunchingChange(true);
            void Promise.resolve(zero.saving)
              .then(() => (current.current === launchedFor ? campaign.submit(RUN, "key") : undefined))
              .catch(() => undefined)
              .finally(() => onLaunchingChange(false));
          }}
        >
          {campaign.action}
        </button>
      </div>
    );
  },
}));

/** An open campaign as a single read returns it. */
function campaign(overrides: Partial<Campaign> = {}): Campaign {
  return {
    campaignId: ID,
    datasetId: "22222222-2222-4222-8222-222222222222",
    customBenchmarkId: null,
    benchmark: "apex-agents/apex-agents",
    benchmarkOrg: "mercor",
    status: "open",
    harness: "codex",
    harnessVersion: "0.156.1",
    provider: "openai",
    model: "gpt-6-luna",
    reasoningEffort: "high",
    taskTotal: 10,
    finishedCount: 0,
    runningCount: 0,
    claimedCount: 0,
    contributorCount: 1,
    scoreSoFar: null,
    publishError: null,
    createdAt: 1,
    updatedAt: 1,
    firedAt: 1,
    completedAt: null,
    endedAt: null,
    publishedAt: null,
    setup: {
      harness: "codex",
      harnessVersion: "0.156.1",
      provider: "openai",
      model: "gpt-6-luna",
      reasoningEffort: "high",
      options: {},
      nAttempts: 1,
      judge: {},
      lane: "gcpbatch",
    },
    viewerRef: ME,
    viewerGroupIds: [],
    viewerCanEnd: false,
    ...overrides,
  };
}

/** One tile of a board. */
function tile(ordinal: number, overrides: Partial<CampaignTask> = {}): CampaignTask {
  return {
    campaignId: ID,
    taskId: `${String(ordinal).padStart(8, "0")}-4444-4444-8444-444444444444`,
    ordinal,
    taskName: `task-${ordinal}`,
    state: "claimed",
    contributorRef: ME,
    contributorLabel: "Ana",
    jobId: null,
    trialId: null,
    reward: null,
    returnCount: 0,
    lastFailure: null,
    finishedAt: null,
    updatedAt: 1,
    ...overrides,
  };
}

/** A group's retry state that names *moved* as its failed tasks with a newer version. */
function retryState(moved: readonly string[]): runGroupsApi.RunGroupOperatorRetryState {
  return {
    canRunAgain: true,
    activeCount: 0,
    pendingCount: 0,
    retryableCount: 1,
    unavailableCount: 0,
    recoverableCount: 0,
    retryableEstimatedUsd: "0",
    regradableCount: 0,
    regradeSkippedDetails: {},
    regradeOnNewest: false,
    voidRerunCount: 0,
    newerVersionTaskIds: [...moved],
  };
}

/** The custom benchmark a Community campaign runs on. */
const BENCHMARK = "77777777-7777-4777-8777-777777777777";

/** A Community campaign whose viewer launched *groupIds*. */
function community(groupIds: readonly string[]): Campaign {
  return campaign({ datasetId: null, customBenchmarkId: BENCHMARK, viewerGroupIds: [...groupIds] });
}

/** The synced rows of the viewer's groups, each naming the newer versions it stores. */
function synced(moved: Record<string, readonly string[]>): void {
  zero.groups = Object.entries(moved).map(([groupId, ids]) => ({
    groupId,
    summary: { group_id: groupId, trial_data_visible: true, newer_version_task_ids: [...ids] },
  }));
}

/** An open tile nobody has claimed, which a moved task needs. */
const OPEN_TILE = tile(1, { state: "open", contributorRef: null, contributorLabel: null });

/** A finished tile at *reward*. */
function finished(ordinal: number, reward: number, overrides: Partial<CampaignTask> = {}): CampaignTask {
  return tile(ordinal, { state: "finished", reward, trialId: TRIAL, finishedAt: 1000 + ordinal, ...overrides });
}

/** Another run group with *reward* on the first *count* tasks. */
function run(digest: string, count: number, reward: number): CampaignComparisonRow {
  return {
    configDigest: digest,
    harness: "codex",
    harnessVersion: "0.150.0",
    modelProvider: "openai",
    modelName: digest,
    reasoningEffort: "high",
    taskMeans: Object.fromEntries(Array.from({ length: count }, (_unused, ordinal) => [String(ordinal), reward])),
  };
}

/** Render a board with these stored and live rows. */
function renderBoard(
  stored: Campaign,
  tiles: readonly CampaignTask[],
  rows: readonly CampaignComparisonRow[] = [],
  {
    duplicateOf = null,
    outsideTrials = 0,
    comparisonError,
  }: { duplicateOf?: readonly string[] | null; outsideTrials?: number; comparisonError?: Error } = {},
) {
  zero.tiles = tiles;
  vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(stored);
  const comparison = vi.spyOn(campaignsApi, "fetchCampaignComparison");
  if (comparisonError) comparison.mockRejectedValue(comparisonError);
  else comparison.mockResolvedValue({ rows, outsideTrials });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={duplicateOf} />
      </QueryClientProvider>,
    ),
  };
}

/** The tile for a benchmark ordinal. */
function tileAt(ordinal: number): HTMLElement {
  const element = document.querySelector<HTMLElement>(`[data-ordinal="${ordinal}"]`);
  if (!element) throw new Error(`no tile ${ordinal}`);
  return element;
}

/** A promise with the function that settles it, so a test decides when a step ends. */
function deferred<T = void>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  push.mockClear();
  zero.client = {};
  zero.campaign = undefined;
  zero.tiles = undefined;
  zero.comparison = undefined;
  zero.connected = true;
  zero.groups = undefined;
  zero.saving = undefined;
  groupLists.mockClear();
  plainLists.mockClear();
});
afterEach(() => vi.restoreAllMocks());

describe("campaign standings", () => {
  /** Missing rows and empty snapshots both build until the payload arrives. */
  it.each([
    { state: "no comparison row", rows: [] },
    { state: "a row with no payload", rows: [{ payload: null }] },
  ])("shows Building from $state and ranks when Zero supplies the payload", async ({ rows }) => {
    zero.comparison = rows;
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)]);
    expect(await screen.findByText("Building")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Ranked run groups" })).toBeNull();

    zero.comparison = [{ payload: {
      outside_trials: 0,
      rows: [{
        config_digest: "other",
        harness: "codex",
        harness_version: "1",
        model_provider: "openai",
        model_name: "other",
        reasoning_effort: "high",
        task_means: { 0: 0.5 },
      }],
    } }];
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("1st of 2 on these 1 tasks")).toBeInTheDocument();
    expect(screen.queryByText("Building")).toBeNull();
    expect(campaignsApi.fetchCampaignComparison).not.toHaveBeenCalled();
  });

  /** A disconnect during Building restarts the read from the saved snapshot. */
  it("reads the stored standings if Zero disconnects while the comparison is Building", async () => {
    zero.comparison = [{ payload: null }];
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)], [run("other", 1, 0.5)]);
    expect(await screen.findByText("Building")).toBeInTheDocument();

    zero.connected = false;
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("1st of 2 on these 1 tasks")).toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);
  });

  /** A Zero snapshot replaces the previous REST failure in the standings panel. */
  it("clears the REST comparison error when Zero supplies a snapshot", async () => {
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)], [], {
      comparisonError: new Error("comparison unavailable"),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");

    zero.comparison = [{ payload: { rows: [], outside_trials: 0 } }];
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("reads third of nine and a difference for the tenth row (AE4)", async () => {
    const tiles = Array.from({ length: 57 }, (_unused, ordinal) => finished(ordinal, 0.5));
    const others = [
      run("top", 57, 0.9),
      run("second", 57, 0.8),
      ...Array.from({ length: 6 }, (_unused, index) => run(`below-${index}`, 57, 0.4 - index / 100)),
      run("tenth", 12, 0.25),
    ];

    renderBoard(campaign({ taskTotal: 240 }), tiles, others);

    const standings = await screen.findByRole("region", { name: "Standings" });
    await within(standings).findByText("3rd of 9 on these 57 tasks");
    const shared = within(within(standings).getByRole("region", { name: "Run groups on shared tasks" })).getByRole("table");
    expect(within(shared).getByRole("row", { name: "openai/tenth +0.25 12" })).toBeInTheDocument();
    expect(within(standings).getByText("This campaign").closest("tr")).toHaveAttribute("aria-current", "true");
  });

  it("says when nothing is comparable and still shows the score", async () => {
    renderBoard(campaign(), [finished(0, 1), finished(1, 0)]);

    const standings = await screen.findByRole("region", { name: "Standings" });
    await within(standings).findByText("Not ranked yet: no other run group has finished all 2 of these tasks.");
    expect(screen.getByRole("region", { name: "Scoreboard" })).toHaveTextContent("0.50");
  });

  it("leaves out a run group sharing one task", async () => {
    renderBoard(campaign(), [finished(0, 0.5), finished(1, 0.5), finished(2, 0.5)], [run("one", 1, 1)]);

    const standings = await screen.findByRole("region", { name: "Standings" });
    await within(standings).findByText("Not ranked yet: no other run group has finished all 3 of these tasks.");
    expect(standings).not.toHaveTextContent("one");
  });

  it("shows an arrow when a landed task moves the team up the ladder", async () => {
    const low = [finished(0, 0.1), finished(1, 0.1)];
    const { rerender, client } = renderBoard(campaign(), low, [run("above", 3, 0.5)]);
    await screen.findByText("2nd of 2 on these 2 tasks");

    zero.tiles = [finished(0, 0.9), finished(1, 0.9)];
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("1st of 2 on these 2 tasks")).toHaveTextContent("up 1");
  });

  it("names a rival run group by the level it ran at, not its stored request", async () => {
    const rival = { ...run("above", 3, 0.5), reasoningEffort: "provider_default", effectiveReasoningEffort: "medium" };
    renderBoard(campaign(), [finished(0, 0.1), finished(1, 0.1)], [rival]);
    const standings = await screen.findByRole("region", { name: "Standings" });
    const model = await within(standings).findByText("openai/above");
    expect(model).toHaveAttribute("title", "openai/above · codex 0.150.0 · medium");
    expect(standings).not.toHaveTextContent("provider_default");
  });

  it("names each rival by its model, says what a difference means, and scrolls after five rows", async () => {
    // Review finding shown invalid: jsdom has no layout, so heights are faked as in
    // four-row-scroll.test.tsx; on the live board the box showed 163 of 363 px (2026-11-10).
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return { height: this.tagName === "THEAD" ? 20 : 10 } as DOMRect;
    });
    const tiles = Array.from({ length: 10 }, (_unused, ordinal) => finished(ordinal, 0.5));
    const rivals = Array.from({ length: 6 }, (_unused, index) => run(`rival-${index}`, 9 - index, 0.4));
    renderBoard(campaign(), tiles, rivals);

    const standings = await screen.findByRole("region", { name: "Standings" });
    const viewport = await within(standings).findByRole("region", { name: "Run groups on shared tasks" });
    const table = within(viewport).getByRole("table");
    // The scroll region carries the name, so a screen reader hears it once.
    expect(table).toHaveAccessibleName("");
    expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Model",
      "Difference",
      "Shared tasks",
    ]);
    expect(within(table).getAllByRole("row")).toHaveLength(7);
    expect(within(table).getByRole("row", { name: "openai/rival-0 +0.10 9" })).toBeInTheDocument();
    expect(viewport).toHaveStyle({ maxHeight: "70px" });
    expect(standings).toHaveTextContent("Above zero, this campaign leads.");
    expect(standings).toHaveTextContent("Not ranked yet: no other run group has finished all 10 of these tasks.");
    expect(standings).not.toHaveTextContent("codex 0.150.0");
  });

  it("prints a difference that rounds to zero without a sign", async () => {
    const tiles = Array.from({ length: 10 }, (_unused, ordinal) => finished(ordinal, 0.5));
    renderBoard(campaign(), tiles, [run("close", 9, 0.504)]);

    const standings = await screen.findByRole("region", { name: "Standings" });
    expect(await within(standings).findByRole("row", { name: "openai/close 0.00 9" })).toBeInTheDocument();
    expect(standings).not.toHaveTextContent("-0.00");
  });

  it("rounds a negative half-cent away from zero, as a positive one", async () => {
    const tiles = Array.from({ length: 10 }, (_unused, ordinal) => finished(ordinal, 0.5));
    renderBoard(campaign(), tiles, [run("behind", 9, 0.625), run("ahead", 8, 0.375)]);

    const standings = await screen.findByRole("region", { name: "Standings" });
    expect(await within(standings).findByRole("row", { name: "openai/behind -0.13 9" })).toBeInTheDocument();
    expect(within(standings).getByRole("row", { name: "openai/ahead +0.13 8" })).toBeInTheDocument();
  });
});

describe("the task grid", () => {
  it("rings only the tasks a launch would claim, and says what each tile means", async () => {
    renderBoard(campaign(), [tile(1, { state: "running", contributorRef: "other", jobId: JOB })]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    fireEvent.pointerDown(tileAt(0), { button: 0, buttons: 1 });
    fireEvent.pointerOver(tileAt(2), { buttons: 1 });

    expect(tileAt(0)).toHaveClass("ring-2");
    expect(tileAt(1)).not.toHaveClass("ring-2");
    expect(screen.getByRole("group", { name: "Benchmark tasks" })).toHaveClass("max-h-[28rem]", "overflow-y-auto");
    expect(screen.getByRole("list", { name: "Tile states" })).toHaveTextContent("Returned");
    expect(screen.getByText("Drag across open tasks to pick a range.")).toBeInTheDocument();
  });

  it("draws every task with its state and fills a range across a drag", async () => {
    renderBoard(campaign(), [tile(2, { state: "running", contributorRef: "other", jobId: JOB })]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    fireEvent.pointerDown(tileAt(0), { button: 0, buttons: 1 });
    fireEvent.pointerOver(tileAt(2), { buttons: 1 });
    fireEvent.pointerOver(tileAt(4), { buttons: 1 });
    fireEvent.click(tileAt(4), { detail: 1 });

    expect(screen.getByRole("spinbutton", { name: "From" })).toHaveValue(1);
    expect(screen.getByRole("spinbutton", { name: "To" })).toHaveValue(5);
    expect(screen.getByText("4 of 9 open")).toBeInTheDocument();
    expect(push).not.toHaveBeenCalled();
  });

  it("does not open a run a drag ended on", async () => {
    renderBoard(campaign(), [tile(1, { state: "running", contributorRef: "other", jobId: JOB })]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    fireEvent.pointerDown(tileAt(0), { button: 0, buttons: 1 });
    fireEvent.pointerOver(tileAt(1), { buttons: 1 });
    fireEvent.click(tileAt(1), { detail: 1 });

    expect(push).not.toHaveBeenCalled();
  });

  it("lets the keyboard pick a tile after a drag let go outside the grid", async () => {
    renderBoard(campaign(), []);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    fireEvent.pointerDown(tileAt(0), { button: 0, buttons: 1 });
    fireEvent.pointerOver(tileAt(2), { buttons: 1 });
    fireEvent.click(tileAt(6), { detail: 0 });

    expect(screen.getByRole("spinbutton", { name: "From" })).toHaveValue(7);
    expect(screen.getByRole("spinbutton", { name: "To" })).toHaveValue(7);
  });

  it("opens the live run from a running tile and the score from a finished one", async () => {
    renderBoard(campaign(), [
      tile(0, { state: "running", jobId: JOB }),
      finished(1, 0.75),
    ]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    fireEvent.click(tileAt(0));
    fireEvent.click(tileAt(1));

    expect(push.mock.calls.map((call) => call[0])).toEqual([
      `/tasks/${tile(0).taskId}?job=${JOB}`,
      `/trials/${TRIAL}`,
    ]);
  });

  it("names who ran a task and that it came back", async () => {
    renderBoard(campaign(), [
      finished(0, 0.75, { contributorLabel: "Sam" }),
      tile(1, { state: "open", contributorRef: null, contributorLabel: null, returnCount: 2, lastFailure: "infrastructure" }),
    ]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    expect(tileAt(0)).toHaveAccessibleName("Task 1: task-0 · finished · Sam · 0.75");
    expect(tileAt(1)).toHaveAccessibleName("Task 2: task-1 · open · returned 2x (infrastructure)");
    expect(tileAt(2)).toHaveAccessibleName("Task 3: open");
  });

  it("marks a finished task the leaderboard cannot count yet, and says so", async () => {
    renderBoard(campaign(), [
      finished(0, 0.75, { contributorLabel: "Sam", lastFailure: "not_comparable" }),
      finished(1, 0.5, { contributorLabel: "Sam", returnCount: 1, lastFailure: "not_comparable" }),
      finished(2, 1, { contributorLabel: "Sam" }),
    ]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    expect(tileAt(0)).toHaveAccessibleName("Task 1: task-0 · finished · Sam · 0.75 · not on the leaderboard yet");
    expect(tileAt(1)).toHaveAccessibleName("Task 2: task-1 · finished · Sam · 0.50 · not on the leaderboard yet · returned 1x");
    expect(tileAt(0).querySelector('[data-mark="not-on-leaderboard"]')).not.toBeNull();
    expect(tileAt(2).querySelector('[data-mark="not-on-leaderboard"]')).toBeNull();
    expect(screen.getByRole("list", { name: "Tile states" })).toHaveTextContent("Scored, not on the leaderboard yet");
  });

  it("says a complete campaign waits to publish while a score is not on the leaderboard", async () => {
    renderBoard(
      campaign({ status: "complete" }),
      [finished(0, 1), finished(1, 1, { lastFailure: "not_comparable" })],
    );

    expect(await screen.findByText("Waiting to publish: 1 finished task is not on the leaderboard yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("draws a 10,000-task benchmark, and one row's update changes one tile", () => {
    const tiles = [tile(0, { state: "running", jobId: JOB }), finished(9_999, 1)];
    const client = new QueryClient();
    const grid = (rows: readonly CampaignTask[]) => (
      <QueryClientProvider client={client}>
        <CampaignTaskGrid taskTotal={10_000} tiles={rows} range={null} />
      </QueryClientProvider>
    );

    const { rerender } = render(grid(tiles));

    expect(document.querySelectorAll("[data-ordinal]")).toHaveLength(10_000);
    const neighbour = tileAt(5_000);
    expect(tileAt(0).className).toContain("animate-[pulse");
    expect(tileAt(9_999)).toHaveAccessibleName(/finished/);

    rerender(grid([{ ...tiles[0]!, state: "finished", reward: 0.5, trialId: TRIAL, updatedAt: 2 }, tiles[1]!]));

    expect(tileAt(0)).toHaveAccessibleName(/0\.50/);
    expect(tileAt(5_000)).toBe(neighbour);
  });

  it("repaints a tile only when something it draws has moved", () => {
    const base = { ordinal: 0, tile: tile(0), selected: false, numbered: true };

    expect(sameTile(base, { ...base, tile: { ...tile(0) } })).toBe(true);
    expect(sameTile(base, { ...base, tile: tile(0, { state: "running" }) })).toBe(false);
    expect(sameTile(base, { ...base, tile: tile(0, { updatedAt: 2 }) })).toBe(false);
    expect(sameTile(base, { ...base, selected: true })).toBe(false);
  });
});

describe("the contributors panel", () => {
  it("lists who holds what, in no ranked order, and marks the viewer", async () => {
    renderBoard(campaign(), [
      tile(0),
      tile(1, { state: "running", jobId: JOB }),
      finished(2, 1, { contributorRef: "sam", contributorLabel: "Sam" }),
      finished(3, 1, { contributorRef: "sam", contributorLabel: "Sam" }),
    ]);

    const team = await screen.findByRole("region", { name: "Contributors" });
    const members = within(team).getAllByRole("listitem");
    expect(members[0]).toHaveTextContent("Ana (you)2 pledged · 1 running · 0 finished");
    expect(members[1]).toHaveTextContent("Sam2 pledged · 0 running · 2 finished");
    expect(team).not.toHaveTextContent(/rank|position|1st|#1/i);
  });
});

describe("what is tested and who is up", () => {
  it("names the benchmark, model, harness and reasoning up front", async () => {
    renderBoard(campaign({ reasoningEffort: null }), []);

    const setup = await screen.findByRole("region", { name: "Setup" });
    expect(setup).toHaveTextContent("BenchmarkApex Agents");
    expect(setup).toHaveTextContent("Modelopenai/gpt-6-luna");
    expect(setup).toHaveTextContent("Harnesscodex 0.156.1");
    expect(setup).toHaveTextContent("Reasoningdefault");
    expect(screen.getByText("Running")).toBeInTheDocument();
  });

  it("opens a Library campaign's benchmark from the Setup panel", async () => {
    renderBoard(campaign(), []);

    const setup = await screen.findByRole("region", { name: "Setup" });
    expect(within(setup).getByRole("link", { name: "Apex Agents" })).toHaveAttribute(
      "href",
      "/benchmarks/22222222-2222-4222-8222-222222222222",
    );
  });

  it("opens a Community campaign's benchmark from the Setup panel", async () => {
    const id = "55555555-5555-4555-8555-555555555555";
    renderBoard(campaign({ datasetId: null, customBenchmarkId: id, benchmarkOrg: null, benchmark: "RandomBench" }), []);

    const setup = await screen.findByRole("region", { name: "Setup" });
    expect(within(setup).getByRole("link", { name: "RandomBench" })).toHaveAttribute("href", `/benchmarks/custom/${id}`);
  });

  it("calls the headline the benchmark score, never a team score", async () => {
    renderBoard(campaign(), [finished(0, 0.5)]);

    const board = await screen.findByRole("region", { name: "Scoreboard" });
    expect(board).toHaveTextContent("0.50benchmark score");
    expect(document.body).not.toHaveTextContent(/team score/i);
  });

  it("shows each contributor's running tasks, each opening its live run", async () => {
    renderBoard(campaign(), [
      tile(0, { state: "running", jobId: JOB }),
      tile(1, { state: "running", jobId: JOB, contributorRef: "sam", contributorLabel: "Sam Lee" }),
      tile(2),
    ]);

    const now = await screen.findByRole("region", { name: "Running now" });
    const rows = within(now).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("Ana (you)1 running");
    expect(within(rows[0]!).getByRole("link", { name: "task-0" })).toHaveAttribute("href", `/tasks/${tile(0).taskId}?job=${JOB}`);
    expect(rows[1]).toHaveTextContent("Sam Lee1 running");
  });

  it("marks a held tile with its holder's initials and leaves an open one numbered", async () => {
    renderBoard(campaign(), [tile(0), tile(1, { contributorRef: "sam", contributorLabel: "Sam Lee" })]);
    await screen.findByRole("group", { name: "Benchmark tasks" });

    expect(tileAt(0)).toHaveTextContent("AN");
    expect(tileAt(1)).toHaveTextContent("SL");
    expect(tileAt(2)).toHaveTextContent("3");
  });
});

describe("a filling campaign", () => {
  /** A campaign still filling, so nothing has fired. */
  const filling = (overrides: Partial<Campaign> = {}) => campaign({ status: "filling", firedAt: null, ...overrides });

  it("shows what is pledged and left, and nothing running or scored", async () => {
    renderBoard(filling(), [tile(0), tile(1), tile(2, { contributorRef: "sam", contributorLabel: "Sam" })]);

    const pledges = await screen.findByRole("region", { name: "Pledges" });
    expect(pledges).toHaveTextContent("3of 10 tasks pledged");
    expect(pledges).toHaveTextContent("7 remaining");
    expect(pledges).toHaveTextContent("Nothing runs until every task is pledged.");
    expect(screen.queryByRole("region", { name: "Scoreboard" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Running now" })).not.toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Tile states" })).toHaveTextContent("Pledged");
    expect(screen.getByText("Filling")).toBeInTheDocument();
  });

  it("pledges a range with no explanation paragraph", /** How pledges wait lives in the Campaigns guide, not under the launch button. */ async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 2 });
    renderBoard(filling(), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Pledge tasks" }));
    expect(screen.queryByText(/Pledged tasks wait|starts every pledge at once/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Nothing runs yet/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Pledge tasks" }));

    await waitFor(() => expect(launch).toHaveBeenCalled());
    expect(await screen.findByText("2 tasks pledged.")).toBeInTheDocument();
  });

  it("hides the starter's cancel once another pledge fires it, and rereads what they may do", async () => {
    const { client, rerender } = renderBoard(filling({ viewerCanEnd: true }), []);
    expect(await screen.findByRole("button", { name: "Cancel campaign" })).toBeInTheDocument();
    const read = vi.mocked(campaignsApi.fetchCampaign);
    const reads = read.mock.calls.length;

    zero.campaign = { ...filling(), status: "open", firedAt: 5 };
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(read.mock.calls.length).toBeGreaterThan(reads));
    expect(screen.queryByRole("button", { name: "Cancel campaign" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "End campaign" })).not.toBeInTheDocument();
  });

  it("lets one who may cancel it for everyone after a second click", async () => {
    const end = vi.spyOn(campaignsApi, "endCampaign").mockResolvedValue();
    renderBoard(filling({ viewerCanEnd: true }), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Cancel campaign" }));
    await user.click(screen.getByRole("button", { name: "Cancel for everyone" }));

    await waitFor(() => expect(end).toHaveBeenCalledWith(ID));
  });

  it("says a campaign cancelled before it filled ran nothing", async () => {
    renderBoard(campaign({ status: "ended", firedAt: null, endedAt: 2 }), []);

    expect(await screen.findByText("This campaign was cancelled before it filled, so nothing ran.")).toBeInTheDocument();
  });
});

describe("the finish", () => {
  /** A finished board can show REST tiles without offering live campaign controls. */
  it("keeps the saved score and hides live controls on a finished campaign", async () => {
    zero.client = undefined;
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 0.5)]);
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), []);
    zero.tiles = undefined;

    await waitFor(() => expect(screen.getByRole("region", { name: "Scoreboard" })).toHaveTextContent("0.50"));
    expect(screen.getByRole("region", { name: "Scoreboard" })).not.toHaveTextContent("running now");
    expect(await screen.findByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(screen.queryByText(/Live updates are paused/)).not.toBeInTheDocument();
    expect(screen.queryByText("Drag across open tasks to pick a range.")).not.toBeInTheDocument();
  });

  /** Refresh remains available while a completed campaign awaits a saved comparison. */
  it("refreshes a finished REST comparison that is still building", async () => {
    zero.client = {};
    zero.tiles = [finished(0, 1)];
    vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(campaign({ status: "complete", publishedAt: 5 }));
    const comparison = vi.spyOn(campaignsApi, "fetchCampaignComparison")
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({ rows: [run("other", 1, 0.5)], outsideTrials: 0 });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Building")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText("1st of 2 on these 1 tasks")).toBeInTheDocument();
    expect(comparison).toHaveBeenCalledTimes(2);
  });

  /** A completed campaign can pick up newly scored peers through its REST fallback. */
  it("refreshes saved standings on a completed campaign while Zero is unavailable", async () => {
    zero.client = undefined;
    zero.connected = false;
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), [finished(0, 1)], [run("old model", 1, 0.5)]);
    expect(await screen.findByText("openai/old model")).toBeInTheDocument();

    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("new model", 1, 0.7)], outsideTrials: 0,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }, { timeout: 300 }));

    expect(await screen.findByText("openai/new model")).toBeInTheDocument();
    expect(screen.queryByText("openai/old model")).toBeNull();
  });

  /** A failed standings read after reauthorization can be retried from the board. */
  it("retries failed standings recovery on a completed campaign", async () => {
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), [finished(0, 1)], [], {
      comparisonError: new Error("comparison unavailable"),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");

    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValueOnce({
      rows: [run("recovered", 1, 0.7)], outsideTrials: 0,
    });
    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }, { timeout: 300 }));

    expect(await screen.findByText("openai/recovered")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  /** An error after Building keeps the button and drops the finished board's pause notice. */
  it("shows only Refresh after a completed comparison's Building read fails", async () => {
    zero.tiles = [finished(0, 1)];
    vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(campaign({ status: "complete", publishedAt: 5 }));
    vi.spyOn(campaignsApi, "fetchCampaignComparison")
      .mockResolvedValueOnce(null)
      .mockRejectedValueOnce(new Error("comparison unavailable"));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Building")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");
    expect(screen.queryByText(/Live updates are paused/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });

  /** A refusal hides standings previously read under the same revocation marker. */
  it("drops previously authorized standings when their refresh is refused", async () => {
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    renderBoard(campaign({ status: "complete", publishedAt: 5 }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();
    vi.mocked(campaignsApi.fetchCampaignComparison).mockRejectedValueOnce(
      new ApiRequestError("Comparison refused", 403),
    );

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Comparison refused");
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
  });

  it("marks the score provisional only while the campaign runs", async () => {
    renderBoard(campaign(), [finished(0, 1), finished(1, 1)], [run("other", 2, 0.5)]);

    const board = await screen.findByRole("region", { name: "Scoreboard" });
    expect(board).toHaveTextContent("provisional");
    expect(screen.queryByRole("region", { name: "Final standing" })).not.toBeInTheDocument();
  });

  it("links a published Community campaign out to its custom benchmark", async () => {
    const id = "55555555-5555-4555-8555-555555555555";
    renderBoard(
      campaign({ status: "complete", publishedAt: 5, datasetId: null, customBenchmarkId: id, benchmarkOrg: null, benchmark: "RandomBench" }),
      [finished(0, 1), finished(1, 1)],
      [run("other", 2, 0.5)],
    );

    const banner = await screen.findByRole("region", { name: "Final standing" });
    expect(within(banner).getByRole("link", { name: "Leaderboard and Analyze" })).toHaveAttribute(
      "href",
      `/benchmarks/custom/${id}?view=analyze`,
    );
  });

  it("links a published campaign out, with its final standing", async () => {
    renderBoard(
      campaign({ status: "complete", publishedAt: 5 }),
      [finished(0, 1), finished(1, 1)],
      [run("other", 2, 0.5)],
    );

    const banner = await screen.findByRole("region", { name: "Final standing" });
    await within(banner).findByText(/Final standing: 1st of 2/);
    // The leaderboard lives under Analyze: the benchmark's first tab lists only its tasks.
    expect(within(banner).getByRole("link", { name: "Leaderboard and Analyze" })).toHaveAttribute(
      "href",
      `/benchmarks/${campaign().datasetId}?view=analyze`,
    );
    expect(screen.getByRole("region", { name: "Scoreboard" })).not.toHaveTextContent("provisional");
    expect(screen.queryByRole("region", { name: "Join this campaign" })).not.toBeInTheDocument();
  });

  it("says while it publishes, and shows a failed publish", async () => {
    const { unmount } = renderBoard(campaign({ status: "complete" }), [finished(0, 1)]);
    await screen.findByText(/Publishing to the leaderboard/);
    unmount();

    renderBoard(campaign({ status: "complete", publishError: "group write refused" }), [finished(0, 1)]);

    expect(await screen.findByRole("alert")).toHaveTextContent("Publishing failed: group write refused");
  });

  it("does not call a standing final when the leaderboard row pools other trials", async () => {
    renderBoard(
      campaign({ status: "complete", publishedAt: 5 }),
      [finished(0, 1), finished(1, 1)],
      [run("other", 2, 0.5)],
      { outsideTrials: 3 },
    );

    const banner = await screen.findByRole("region", { name: "On its own trials" });
    await within(banner).findByText(/On its own trials: 1st of 2/);
    expect(banner).not.toHaveTextContent("Final standing");
  });

  it("keeps an ended campaign's score provisional while its started tasks finish", async () => {
    renderBoard(campaign({ status: "ended" }), [finished(0, 1), tile(1, { state: "running" })]);

    expect(await screen.findByRole("region", { name: "Scoreboard" })).toHaveTextContent("provisional");
    expect(screen.getByRole("region", { name: "Standings" })).toHaveTextContent("provisional");
  });

  it("says an ended campaign does not publish", async () => {
    renderBoard(campaign({ status: "ended" }), [finished(0, 1)]);

    expect(await screen.findByText(/It does not publish, and its scored trials stay public/)).toBeInTheDocument();
  });

  it("claims nothing about other run groups when their read fails", async () => {
    renderBoard(campaign(), [finished(0, 1), finished(1, 1)], [], {
      comparisonError: new Error("comparison unavailable"),
    });

    expect(await screen.findByRole("alert")).toHaveTextContent("comparison unavailable");
    expect(screen.queryByText(/No other run group covers/)).not.toBeInTheDocument();
  });

  it("shows no final standing from the open campaign's rows while the finish rereads them", async () => {
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1), finished(1, 1)], [run("other", 2, 0.5)]);
    await screen.findByText("1st of 2 on these 2 tasks");
    vi.mocked(campaignsApi.fetchCampaignComparison).mockReturnValue(new Promise(() => undefined));

    zero.campaign = { status: "complete" };
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("region", { name: "Final standing" })).not.toHaveTextContent("Final standing:");
  });

  it("rereads the ladder when a watched campaign finishes, so its final standing is current", async () => {
    const { rerender, client } = renderBoard(campaign(), [finished(0, 0.5)]);
    await waitFor(() => expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1));

    zero.campaign = { status: "complete" };
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2));
  });

  it("moves to the replica's status with no second read", async () => {
    const stored = campaign();
    zero.campaign = { campaignId: ID, status: "complete", taskTotal: 10, publishError: null };
    renderBoard(stored, [finished(0, 1)]);

    expect(await screen.findByRole("region", { name: "Final standing" })).toBeInTheDocument();
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(1);
  });
});

describe("with no replica", () => {
  it("shows the stored board, says live updates paused, and only a click rereads it", async () => {
    zero.client = undefined;
    const read = vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 0.5)]);
    const { client } = renderBoard(campaign(), []);
    zero.tiles = undefined;

    expect(await screen.findByText(/Live updates are paused/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("region", { name: "Scoreboard" })).toHaveTextContent("0.50"));
    expect(read).toHaveBeenCalledTimes(1);
    const query = client.getQueryCache().find({ queryKey: campaignKeys.tasks(identityStore.PRESETS.contributor.userId, ID) });
    expect((query?.options as { refetchInterval?: unknown }).refetchInterval).toBeUndefined();

    await userEvent.setup().click(screen.getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  });

  it("falls back the same way when the replica revokes this viewer", async () => {
    const read = vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 0.5)]);
    renderBoard(campaign(), []);
    zero.tiles = { zeroReadRevokedAt: 1 };

    await screen.findByRole("region", { name: "Scoreboard" });
    expect(read).toHaveBeenCalled();
  });
});

describe("before the tiles arrive", () => {
  it("reads the stored tiles while a connected replica delivers none", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 0.5)]);
    const { rerender, client } = renderBoard(campaign(), []);
    zero.tiles = undefined;
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    await screen.findByRole("group", { name: "Benchmark tasks" });
    expect(document.querySelector("[data-ordinal]")).not.toBeNull();
  });

  it("draws no tile, so a taken task never reads as open", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockReturnValue(new Promise(() => undefined));
    const { rerender, client } = renderBoard(campaign(), []);
    await screen.findByRole("region", { name: "Scoreboard" });
    zero.tiles = undefined;
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    await screen.findByText("loading…");
    expect(document.querySelector("[data-ordinal]")).toBeNull();
    expect(screen.queryByRole("region", { name: "Join this campaign" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Scoreboard" })).not.toBeInTheDocument();
  });

  it("shows a failed tile read in place of an empty board", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockRejectedValue(new Error("tiles unavailable"));
    const { rerender, client } = renderBoard(campaign(), []);
    zero.tiles = undefined;
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("tiles unavailable");
    expect(screen.queryByRole("region", { name: "Scoreboard" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument();
  });
});

describe("joining", () => {
  it("closes the launcher without launching anything", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange");
    renderBoard(campaign(), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Close" }));

    expect(screen.getByRole("button", { name: "Set up my run" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Join campaign" })).not.toBeInTheDocument();
    expect(launch).not.toHaveBeenCalled();
  });

  it("counts a single claimed task in the singular", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 1 });
    renderBoard(campaign(), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    await screen.findByText("1 task claimed.");
  });

  it("starts on the next open tasks", async () => {
    renderBoard(campaign(), [tile(0), tile(1)]);

    await screen.findByRole("region", { name: "Join this campaign" });
    expect(screen.getByRole("spinbutton", { name: "From" })).toHaveValue(3);
    expect(screen.getByRole("spinbutton", { name: "To" })).toHaveValue(10);
    expect(screen.getByText("8 of 8 open")).toBeInTheDocument();
  });

  it("launches the open tasks of the range and says how many it claimed", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 8 });
    renderBoard(campaign(), [tile(0), tile(1)]);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    expect(screen.getByText("launching 8 of 10")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    await screen.findByText("8 tasks claimed.");
    expect(launch).toHaveBeenCalledWith({
      target: { campaignId: ID },
      fromOrdinal: 2,
      toOrdinal: 9,
      maxTasks: 8,
      idempotencyKey: "key",
      run: RUN,
    });
  });

  it("sends the whole range, so a task given back past the last open tile can be claimed", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 8 });
    renderBoard(campaign(), [tile(8), tile(9)]);
    const user = userEvent.setup();

    fireEvent.change(await screen.findByRole("spinbutton", { name: "To" }), { target: { value: "10" } });
    await user.click(screen.getByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    await waitFor(() => expect(launch).toHaveBeenCalled());
    expect(launch.mock.calls[0]?.[0]).toMatchObject({ fromOrdinal: 0, toOrdinal: 9, maxTasks: 8 });
  });

  it("keeps the count a join first showed when a retry replays its claimed pieces", async () => {
    const launch = vi
      .spyOn(campaignsApi, "launchCampaignRange")
      .mockImplementationOnce(async () => {
        zero.tiles = [tile(0), tile(1), tile(2)];
        throw new campaignsApi.CampaignRangeError("3 tasks claimed, then: refused", ID, 3);
      })
      .mockResolvedValue({ campaignId: ID, claimed: 10 });
    renderBoard(campaign(), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));
    await screen.findByText("launching 7 of 10");
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    await waitFor(() => expect(launch).toHaveBeenCalledTimes(2));
    expect(launch.mock.calls.map(([input]) => input.maxTasks)).toEqual([10, 10]);
  });

  it("holds the range and the form while a join is in flight", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockReturnValue(new Promise(() => undefined));
    renderBoard(campaign(), [tile(0)]);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    expect(screen.getByRole("spinbutton", { name: "To" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    const before = (screen.getByRole("spinbutton", { name: "From" }) as HTMLInputElement).value;

    fireEvent.click(tileAt(7), { detail: 1 });

    expect(screen.getByRole("spinbutton", { name: "From" })).toHaveValue(Number(before));
  });

  // A join's own claims move the automatic range, which the form must not follow mid-launch.
  it.each([
    ["moves the default range on", 20],
    ["leaves no open task to start the default range from", 10],
  ])("keeps the default range a join started on while its own claims %s", async (_case, taskTotal) => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockReturnValue(new Promise(() => undefined));
    const { rerender, client } = renderBoard(campaign({ taskTotal }), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));
    zero.tiles = Array.from({ length: 10 }, (_unused, ordinal) => tile(ordinal));
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(screen.getByRole("spinbutton", { name: "From" })).toHaveValue(1);
    expect(screen.getByRole("spinbutton", { name: "To" })).toHaveValue(10);
  });

  /** A rerun ends while the join is saving: the join stays held and submits the range it was clicked on. */
  it("keeps a running join's range and form held when a Use latest version rerun finishes under it", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 9 });
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockResolvedValue(retryState(["t2"]));
    const rerun = deferred<never>();
    vi.spyOn(runGroupsApi, "rerunRunGroup").mockReturnValue(rerun.promise);
    const save = deferred();
    zero.saving = save.promise;
    synced({ g1: ["t2"] });
    const { rerender, client } = renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Use latest version" }));
    await screen.findByRole("button", { name: "Starting…" });
    await user.click(screen.getByRole("button", { name: "Join campaign" }));
    rerun.resolve({} as never);
    await screen.findByRole("button", { name: "Use latest version" });

    expect(screen.getByRole("spinbutton", { name: "To" })).toBeDisabled();
    zero.tiles = Array.from({ length: 10 }, (_unused, ordinal) =>
      tile(ordinal, { contributorRef: "other-ref", contributorLabel: "Bo" }),
    );
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
    save.resolve();

    await waitFor(() => expect(launch).toHaveBeenCalledTimes(1));
    expect(launch.mock.calls[0]?.[0]).toMatchObject({ fromOrdinal: 1, toOrdinal: 9, maxTasks: 9 });
  });

  /** The join settles first: the rerun alone holds the form until it ends. */
  it("keeps the form held by a rerun after the join settles, and frees it when both are done", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 9 });
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockResolvedValue(retryState(["t2"]));
    const rerun = deferred<never>();
    vi.spyOn(runGroupsApi, "rerunRunGroup").mockReturnValue(rerun.promise);
    synced({ g1: ["t2"] });
    renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Use latest version" }));
    await screen.findByRole("button", { name: "Starting…" });
    await user.click(screen.getByRole("button", { name: "Join campaign" }));
    await screen.findByText("9 tasks claimed.");

    expect(screen.getByRole("spinbutton", { name: "To" })).toBeDisabled();
    rerun.resolve({} as never);
    await waitFor(() => expect(screen.getByRole("spinbutton", { name: "To" })).toBeEnabled());
  });

  it("submits the range it was clicked on when other claims land during its model save", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 10 });
    let finishSave = () => {};
    zero.saving = new Promise<void>((resolve) => {
      finishSave = resolve;
    });
    const { rerender, client } = renderBoard(campaign({ taskTotal: 20 }), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));
    zero.tiles = Array.from({ length: 10 }, (_unused, ordinal) =>
      tile(ordinal, { contributorRef: "other-ref", contributorLabel: "Bo" }),
    );
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
    finishSave();

    await waitFor(() => expect(launch).toHaveBeenCalledTimes(1));
    expect(launch.mock.calls[0]?.[0]).toMatchObject({ fromOrdinal: 0, toOrdinal: 9 });
  });

  it("shows no notice under a running campaign's join, and no note on keys or what is public", async () => {
    renderBoard(campaign(), []);

    const join = await screen.findByRole("region", { name: "Join this campaign" });

    expect(join).not.toHaveTextContent("Compute is metered and not charged yet.");
    expect(join).not.toHaveTextContent("your own API key or sign-in");
    expect(join).not.toHaveTextContent(/are public to/);
    expect(screen.getByRole("button", { name: "Set up my run" }).nextElementSibling).toBeNull();

    // The opened launcher gets no notice either; the mock renders it right after its count line.
    await userEvent.setup().click(screen.getByRole("button", { name: "Set up my run" }));
    expect(screen.getByText(/^launching \d+ of \d+$/).nextElementSibling).toBeEmptyDOMElement();
  });

  it("shows no notice under a filling campaign's Pledge tasks either", async () => {
    renderBoard(campaign({ status: "filling", firedAt: null }), []);

    const join = await screen.findByRole("region", { name: "Join this campaign" });

    expect(join).not.toHaveTextContent(/Pledged tasks wait|are public to|your own API key or sign-in/);
    expect(screen.getByRole("button", { name: "Pledge tasks" }).nextElementSibling).toBeNull();
  });

  it("caps a join at the count the form showed, however stale its tiles are", async () => {
    zero.client = undefined;
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([tile(3)]);
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: ID, claimed: 9 });
    renderBoard(campaign(), []);
    zero.tiles = undefined;
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    expect(screen.getByText("launching 9 of 10")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    await waitFor(() => expect(launch).toHaveBeenCalledWith(expect.objectContaining({ maxTasks: 9 })));
  });

  it("reloads the viewer's groups when a later piece is refused", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockRejectedValue(
      new campaignsApi.CampaignRangeError("500 tasks claimed, then: refused", ID, 500),
    );
    renderBoard(campaign(), [tile(0)]);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Set up my run" }));
    const reads = vi.mocked(campaignsApi.fetchCampaign).mock.calls.length;
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(reads + 1));
  });

  it("refuses a range with nothing open", async () => {
    renderBoard(campaign({ taskTotal: 2 }), [tile(0), tile(1)]);

    expect(await screen.findByRole("button", { name: "Set up my run" })).toBeDisabled();
  });

  it("gives back the viewer's waiting tasks through their groups", async () => {
    const cancel = vi.spyOn(runGroupsApi, "cancelRunGroup").mockResolvedValue({} as never);
    renderBoard(campaign({ viewerGroupIds: ["g1", "g2"] }), [
      tile(0),
      tile(1, { state: "running" }),
      tile(2, { contributorRef: "sam" }),
    ]);

    await screen.findByText(/You have 1 task that has not started/);
    await userEvent.setup().click(screen.getByRole("button", { name: "Give them back" }));

    await waitFor(() => expect(cancel).toHaveBeenCalledTimes(2));
    expect(cancel.mock.calls.map((call) => call[0])).toEqual(["g1", "g2"]);
  });

  it("draws the newer-version banner from the synced rows and reads no retry state on load", async () => {
    const read = vi.spyOn(runGroupsApi, "fetchRunGroupRetryState");
    synced({ g1: [], g2: ["t2"], g3: ["t3"], someone: ["t9"] });
    renderBoard(community(["g1", "g2", "g3"]), [tile(0), OPEN_TILE]);

    expect(await screen.findByText("2 of your failed tasks have a newer version.")).toBeInTheDocument();
    expect(groupLists).toHaveBeenCalledWith({ kind: "custom", id: BENCHMARK }, true);
    // Only the viewer's own rows sync: the benchmark's whole group list is never mounted.
    expect(plainLists).not.toHaveBeenCalledWith(expect.anything(), true);
    expect(read).not.toHaveBeenCalled();
  });

  it("reruns the viewer's failed tasks that have a newer version", async () => {
    const moved: Record<string, string[]> = { g1: [], g2: ["t2"], g3: ["t3"] };
    synced(moved);
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockImplementation((groupId) =>
      Promise.resolve(retryState(moved[groupId] ?? [])),
    );
    const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockResolvedValue({} as never);
    renderBoard(community(["g1", "g2", "g3"]), [tile(0), OPEN_TILE]);

    expect(await screen.findByText("2 of your failed tasks have a newer version.")).toBeInTheDocument();
    const reads = vi.mocked(campaignsApi.fetchCampaign).mock.calls.length;
    await userEvent.setup().click(screen.getByRole("button", { name: "Use latest version" }));

    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(2));
    expect(vi.mocked(runGroupsApi.fetchRunGroupRetryState).mock.calls.map(([groupId]) => groupId)).toEqual(["g2", "g3"]);
    expect(rerun.mock.calls.map(([groupId, , scope]) => [groupId, scope])).toEqual([
      ["g2", "newer_versions"],
      ["g3", "newer_versions"],
    ]);
    await waitFor(() => expect(vi.mocked(campaignsApi.fetchCampaign).mock.calls.length).toBeGreaterThan(reads));
  });

  it("holds Use latest version while a join is in flight", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockReturnValue(new Promise(() => undefined));
    synced({ g1: ["t2"] });
    renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);
    const user = userEvent.setup();

    expect(await screen.findByRole("button", { name: "Use latest version" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Set up my run" }));
    await user.click(screen.getByRole("button", { name: "Join campaign" }));

    expect(screen.getByRole("button", { name: "Use latest version" })).toBeDisabled();
  });

  it("holds the range and the form while Use latest version starts", async () => {
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockResolvedValue(retryState(["t2"]));
    vi.spyOn(runGroupsApi, "rerunRunGroup").mockReturnValue(new Promise(() => undefined));
    synced({ g1: ["t2"] });
    renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "Use latest version" }));

    await waitFor(() => expect(screen.getByRole("spinbutton", { name: "To" })).toBeDisabled());
    const before = (screen.getByRole("spinbutton", { name: "From" }) as HTMLInputElement).value;
    fireEvent.click(tileAt(7), { detail: 1 });
    expect(screen.getByRole("spinbutton", { name: "From" })).toHaveValue(Number(before));
  });

  it("says when a run's retry state cannot be read at the press and still reruns the others", async () => {
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockImplementation((groupId) =>
      groupId === "g1" ? Promise.reject(new Error("retry state unavailable")) : Promise.resolve(retryState(["t2"])),
    );
    const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockResolvedValue({} as never);
    synced({ g1: ["t1"], g2: ["t2"] });
    renderBoard(community(["g1", "g2"]), [tile(0), OPEN_TILE]);

    expect(await screen.findByText("2 of your failed tasks have a newer version.")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Use latest version" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("retry state unavailable");
    expect(rerun.mock.calls.map(([groupId, , scope]) => [groupId, scope])).toEqual([["g2", "newer_versions"]]);
  });

  it("counts a task two of the viewer's runs failed once and reruns it once", async () => {
    // Run 1 failed the task, its tile reopened, run 2 claimed and failed it.
    let landed = false;
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockImplementation(() =>
      Promise.resolve(retryState(landed ? [] : ["t1"])),
    );
    const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockImplementation(() => {
      landed = true;
      return Promise.resolve({} as never);
    });
    synced({ g1: ["t1"], g2: ["t1"] });
    renderBoard(community(["g1", "g2"]), [tile(0), OPEN_TILE]);

    expect(await screen.findByText("1 of your failed tasks has a newer version.")).toBeInTheDocument();
    const reads = vi.mocked(campaignsApi.fetchCampaign).mock.calls.length;
    await userEvent.setup().click(screen.getByRole("button", { name: "Use latest version" }));

    // The press ends by reading the campaign again, after every group had its turn.
    await waitFor(() => expect(vi.mocked(campaignsApi.fetchCampaign).mock.calls.length).toBeGreaterThan(reads));
    expect(rerun).toHaveBeenCalledTimes(1);
    expect(rerun.mock.calls[0]?.[0]).toBe("g1");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("still reruns the next group when one group's rerun is refused, and shows that refusal", async () => {
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockImplementation((groupId) =>
      Promise.resolve(retryState(groupId === "g1" ? ["t1"] : ["t2"])),
    );
    const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockImplementation((groupId) =>
      groupId === "g1" ? Promise.reject(new Error("this run's tile was taken")) : Promise.resolve({} as never),
    );
    synced({ g1: ["t1"], g2: ["t2"] });
    renderBoard(community(["g1", "g2"]), [tile(0), OPEN_TILE]);

    expect(await screen.findByText("2 of your failed tasks have a newer version.")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Use latest version" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("this run's tile was taken");
    expect(rerun.mock.calls.map(([groupId]) => groupId)).toEqual(["g1", "g2"]);
  });

  it("resends a group's rerun under its key for the same tasks, and a fresh key once others moved", async () => {
    let newer = ["t-a"];
    vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockImplementation(() => Promise.resolve(retryState(newer)));
    // The first two answers are lost: the run may have been stored, so the key is kept.
    const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockImplementation(() =>
      rerun.mock.calls.length <= 2 ? Promise.reject(new Error("gateway timeout")) : Promise.resolve({} as never),
    );
    synced({ g1: ["t-a"] });
    renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);
    const user = userEvent.setup();
    const press = async () => {
      await waitFor(() => expect(screen.getByRole("button", { name: "Use latest version" })).toBeEnabled());
      await user.click(screen.getByRole("button", { name: "Use latest version" }));
    };

    await screen.findByText("1 of your failed tasks has a newer version.");
    await press();
    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(1));
    await press();
    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(2));
    // Another task's fix moves it; the press reads the retry state again before its rerun.
    newer = ["t-b"];
    await press();
    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(3));

    const keys = rerun.mock.calls.map(([, key]) => key);
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[0]);
  });

  it("shows the banner when a synced row gains a newer version, with no retry state read", async () => {
    const read = vi.spyOn(runGroupsApi, "fetchRunGroupRetryState");
    synced({ g1: [] });
    const { rerender, client } = renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);
    await waitFor(() => expect(groupLists).toHaveBeenCalledWith({ kind: "custom", id: BENCHMARK }, true));
    expect(screen.queryByText(/of your failed tasks/)).not.toBeInTheDocument();

    // A push of task 1's fix moves its open tile, and the group's row is stored again.
    zero.tiles = [tile(0), { ...OPEN_TILE, taskId: "t-new", updatedAt: 2 }];
    synced({ g1: ["t-new"] });
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("1 of your failed tasks has a newer version.")).toBeInTheDocument();
    expect(read).not.toHaveBeenCalled();
  });

  it("offers no Use latest version when none of the viewer's tasks has a newer one", async () => {
    synced({ g1: [] });
    renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);

    await waitFor(() => expect(groupLists).toHaveBeenCalledWith({ kind: "custom", id: BENCHMARK }, true));
    expect(screen.queryByRole("button", { name: "Use latest version" })).not.toBeInTheDocument();
  });

  it("shows no banner and reads no retry state while Zero has not delivered the group rows", async () => {
    // A task has a newer version, so any REST read standing in for the rows would draw the banner.
    const read = vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockResolvedValue(retryState(["t2"]));
    renderBoard(community(["g1"]), [tile(0), OPEN_TILE]);

    await waitFor(() => expect(groupLists).toHaveBeenCalledWith({ kind: "custom", id: BENCHMARK }, true));
    expect(screen.queryByText(/of your failed tasks/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Use latest version" })).not.toBeInTheDocument();
    expect(read).not.toHaveBeenCalled();
  });

  it("counts and reruns only the viewer's group when another person's row of the benchmark is synced", async () => {
    // A client evaluates `ownForSource` without the server's list, so a row synced for another
    // page can reach it; the hook keeps only the campaign's `viewerGroupIds`.
    const moved: Record<string, string[]> = { mine: ["t2"], theirs: ["t3", "t4"] };
    synced(moved);
    const read = vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockImplementation((groupId) =>
      Promise.resolve(retryState(moved[groupId] ?? [])),
    );
    const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockResolvedValue({} as never);
    renderBoard(community(["mine"]), [tile(0), OPEN_TILE]);

    expect(await screen.findByText("1 of your failed tasks has a newer version.")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Use latest version" }));

    await waitFor(() => expect(rerun).toHaveBeenCalledTimes(1));
    expect(read.mock.calls.map(([groupId]) => groupId)).toEqual(["mine"]);
    expect(rerun.mock.calls.map(([groupId]) => groupId)).toEqual(["mine"]);
  });

  it("reads no group rows for Use latest version when no tile is open, or off a custom benchmark", async () => {
    const read = vi.spyOn(runGroupsApi, "fetchRunGroupRetryState");
    synced({ g1: ["t1"], g2: ["t2"] });
    const { unmount } = renderBoard(community(["g1", "g2"]), [tile(0), finished(1, 1)]);

    await screen.findByRole("button", { name: "Give them back" });
    expect(groupLists).not.toHaveBeenCalledWith(expect.anything(), true);
    expect(screen.queryByText(/of your failed tasks/)).not.toBeInTheDocument();
    unmount();

    renderBoard(campaign({ viewerGroupIds: ["g1", "g2"] }), [tile(0), OPEN_TILE]);
    await screen.findByRole("button", { name: "Give them back" });
    expect(groupLists).not.toHaveBeenCalledWith(expect.anything(), true);
    expect(read).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Use latest version" })).not.toBeInTheDocument();
  });

  it("waits for every give-back and rereads the board when one is refused", async () => {
    let finish: (value: never) => void = () => undefined;
    vi.spyOn(runGroupsApi, "cancelRunGroup")
      .mockRejectedValueOnce(new Error("refused"))
      .mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
    renderBoard(campaign({ viewerGroupIds: ["g1", "g2"] }), [tile(0)]);
    const button = await screen.findByRole("button", { name: "Give them back" });
    const reads = vi.mocked(campaignsApi.fetchCampaign).mock.calls.length;

    await userEvent.setup().click(button);

    expect(button).toBeDisabled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    finish({} as never);
    expect(await screen.findByRole("alert")).toHaveTextContent("refused");
    await waitFor(() => expect(vi.mocked(campaignsApi.fetchCampaign).mock.calls.length).toBeGreaterThan(reads));
  });
});

describe("losing access", () => {
  /** A new replica row cannot let an old REST result authorize the suspended board. */
  it("keeps old viewer fields and standings hidden when the revocation marker clears", async () => {
    const { rerender, client } = renderBoard(campaign({ viewerCanEnd: true }), [finished(0, 1)], [run("previous", 1, 0.5)]);
    expect(await screen.findByRole("button", { name: "End campaign" })).toBeInTheDocument();
    expect(await screen.findByText("openai/previous")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockResolvedValue({
      rows: [run("fresh", 1, 0.7)], outsideTrials: 0,
    });
    /** Rerender the board on the same query client. */
    function updateReplica() {
      rerender(
        <QueryClientProvider client={client}>
          <CampaignBoard campaignId={ID} duplicateOf={null} />
        </QueryClientProvider>,
      );
    }
    zero.campaign = { zeroReadRevokedAt: Date.now() };
    updateReplica();
    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2));

    zero.campaign = { status: "open" };
    updateReplica();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
    expect(screen.queryByText("openai/previous")).toBeNull();
    expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2);
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);

    authorization.resolve(campaign({ viewerCanEnd: false }));
    expect(await screen.findByText("openai/fresh")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "End campaign" })).toBeNull();
  });

  /** A comparison-only revocation hides the old rankings until both fresh REST reads finish. */
  it("reauthorizes and reloads standings when only the comparison is revoked", async () => {
    zero.campaign = campaign();
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)], [run("old model", 1, 0.5)]);
    expect(await screen.findByText("openai/old model")).toBeInTheDocument();

    const authorization = deferred<Campaign>();
    const latest = deferred<campaignsApi.CampaignComparison>();
    vi.mocked(campaignsApi.fetchCampaign).mockReturnValueOnce(authorization.promise);
    vi.mocked(campaignsApi.fetchCampaignComparison).mockReturnValueOnce(latest.promise);
    zero.comparison = { zeroReadRevokedAt: Date.now() };
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2), { timeout: 300 });
    expect(screen.queryByText("openai/old model")).toBeNull();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);

    authorization.resolve(campaign());
    await waitFor(() => expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("openai/old model")).toBeNull();

    latest.resolve({ rows: [run("new model", 1, 0.7)], outsideTrials: 0 });
    expect(await screen.findByText("openai/new model")).toBeInTheDocument();
  });

  /** Show the board, then take its replica reads away while it stays open. */
  async function revokeBoard(nextRead: () => Promise<Campaign>, comparisonOnly = false) {
    const { rerender, client } = renderBoard(campaign(), [finished(0, 1)]);
    await screen.findByRole("region", { name: "Task grid" });
    vi.mocked(campaignsApi.fetchCampaign).mockImplementation(nextRead);
    const revoked = { zeroReadRevokedAt: Date.now() };
    if (comparisonOnly) zero.comparison = revoked;
    else {
      zero.campaign = revoked;
      zero.tiles = revoked;
    }
    rerender(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
  }

  /** Either a revoked board read or a revoked comparison requires fresh authority. */
  it.each([
    { read: "campaign and tiles", comparisonOnly: false },
    { read: "comparison", comparisonOnly: true },
  ])("shows the refusal when the $read is revoked and REST denies access", async ({ comparisonOnly }) => {
    await revokeBoard(() => Promise.reject(new Error("gone")), comparisonOnly);

    expect(await screen.findByRole("alert")).toHaveTextContent("gone");
    expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument();
    expect(campaignsApi.fetchCampaignComparison).toHaveBeenCalledTimes(1);
  });

  it("hides the cached board until the reread lands", async () => {
    await revokeBoard(() => new Promise(() => undefined));

    await waitFor(() => expect(screen.queryByRole("region", { name: "Task grid" })).not.toBeInTheDocument());
  });

  it("keeps the board when the reread still allows it", async () => {
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockResolvedValue([finished(0, 1)]);
    await revokeBoard(() => Promise.resolve(campaign()));

    await waitFor(() => expect(campaignsApi.fetchCampaign).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("region", { name: "Task grid" })).toBeInTheDocument();
    expect(tileAt(0)).toHaveAttribute("title", expect.stringContaining("finished"));
  });
});

describe("the rest of the board", () => {
  it("shows a duplicate start how this campaign differs", async () => {
    renderBoard(campaign(), [], [], { duplicateOf: ["reasoning_effort", "lane"] });

    expect(await screen.findByText(/differs from what you picked on reasoning effort, lane/)).toBeInTheDocument();
  });

  it("says a duplicate start matched when nothing differs", async () => {
    renderBoard(campaign(), [], [], { duplicateOf: [] });

    expect(await screen.findByText(/Its setup matches what you picked/)).toBeInTheDocument();
  });

  it("tells a duplicate that landed on a filling campaign it already holds the setup", async () => {
    renderBoard(campaign({ status: "filling", firedAt: null }), [], [], { duplicateOf: [] });

    expect(await screen.findByText(/This campaign already holds this setup, so no second one was made\./)).toBeInTheDocument();
    expect(screen.queryByText(/already open/)).not.toBeInTheDocument();
  });

  it("notes other public trials of this setup", async () => {
    renderBoard(campaign(), [], [], { outsideTrials: 12 });

    expect(await screen.findByText(/12 other trials of this setup are already public/)).toBeInTheDocument();
  });

  it("lists the newest finished tasks first", async () => {
    renderBoard(campaign(), [finished(0, 0.25), finished(1, 0.75, { contributorLabel: "Sam" })]);

    const feed = await screen.findByRole("region", { name: "Live feed" });
    const rows = within(feed).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("task-1Sam · 0.75");
    expect(rows[1]).toHaveTextContent("task-0Ana · 0.25");
  });

  it("ends a campaign after a second click, for one who may", async () => {
    const end = vi.spyOn(campaignsApi, "endCampaign").mockResolvedValue();
    renderBoard(campaign({ viewerCanEnd: true }), []);
    const user = userEvent.setup();

    await user.click(await screen.findByRole("button", { name: "End campaign" }));
    expect(end).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "End for good" }));

    await waitFor(() => expect(end).toHaveBeenCalledWith(ID));
  });

  it("offers no end to one who may not", async () => {
    renderBoard(campaign(), []);

    await screen.findByRole("region", { name: "Scoreboard" });
    expect(screen.queryByRole("button", { name: "End campaign" })).not.toBeInTheDocument();
  });
});

/** How each campaign-board row of the mark table is arranged: the page left showing what the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "stored data cached with a retained error": async () => {
    zero.tiles = [];
    vi.spyOn(campaignsApi, "fetchCampaign")
      .mockResolvedValueOnce(campaign())
      .mockRejectedValue(new Error("campaign unavailable"));
    vi.spyOn(campaignsApi, "fetchCampaignComparison").mockResolvedValue({ rows: [], outsideTrials: 0 });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><CampaignBoard campaignId={ID} duplicateOf={null} /></QueryClientProvider>,
      client,
      key: ["campaigns"],
      url: `/campaigns/${ID}`,
      loaded: () => screen.findByRole("region", { name: "Scoreboard" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "campaign read, tiles pending": async () => {
    zero.tiles = undefined;
    vi.spyOn(campaignsApi, "fetchCampaign").mockResolvedValue(campaign());
    vi.spyOn(campaignsApi, "fetchCampaignComparison").mockResolvedValue({ rows: [], outsideTrials: 0 });
    vi.spyOn(campaignsApi, "fetchCampaignTasks").mockReturnValue(new Promise(() => undefined));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CampaignBoard campaignId={ID} duplicateOf={null} />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(client.getQueryData(campaignKeys.detail(identityStore.PRESETS.contributor.userId, ID))).toBeDefined());
    await screen.findByText("loading…");
  },
  "stored data and tiles with no error": async () => {
    renderBoard(campaign(), []);
    await screen.findByRole("region", { name: "Scoreboard" });
  },
};

it("has an arrangement for every campaign-board row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("campaign-board").map((row) => row.state).sort());
});

it.each(markCases("campaign-board"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/campaigns/${ID}`);
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
