import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { useEffect, useRef, type ReactNode } from "react";
import { afterEach, beforeEach, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import type { Campaign, CampaignComparisonRow, CampaignTask } from "@/data/campaigns-client";
import * as identityStore from "@/lib/identity-store";

import { CampaignBoard } from "./campaign-board";

const ID = "11111111-1111-4111-8111-111111111111";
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
      compacts: false,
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
  /** Keep the same query cache while applying a changed replica answer. */
  const board = () => (
    <QueryClientProvider client={client}>
      <CampaignBoard campaignId={ID} duplicateOf={duplicateOf} />
    </QueryClientProvider>
  );
  const view = render(board());
  return { client, ...view, redraw: () => view.rerender(board()) };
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

export { campaign, deferred, finished, groupLists, ID, plainLists, push, renderBoard, run, RUN, tile, tileAt, TRIAL, zero };
