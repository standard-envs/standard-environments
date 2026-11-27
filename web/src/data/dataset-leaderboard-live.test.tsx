import { QueryClient, focusManager } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { IdentityProvider } from "@/lib/identity";
import { BenchmarkCacheProvider } from "@/lib/benchmark-cache/provider";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import * as datasetApi from "./dataset-client";
import { useDatasetLeaderboard } from "./hooks";

/** Counts the saved-result cache's clears: the wrapper makes one per pass an event starts. */
const cacheClear = vi.hoisted(() => vi.fn(async () => {}));

vi.mock("@/lib/benchmark-cache/client", () => ({
  setBenchmarkCache: vi.fn(),
  /** Stand in for the saved-result cache, holding nothing between reads. */
  BenchmarkCache: class {
    epoch = 1;
    /** Bind the fake cache to its verified identity scope. */
    constructor(readonly scope: string) {}
    /** Report no identity change. */
    async open() { return false; }
    /** Keep the one generation. */
    async synchronize() {}
    /** Hold no saved result. */
    async get() { return undefined; }
    /** Accept a saved result and drop it. */
    async put() {}
    /** Drop nothing, and count the call. */
    clear = cacheClear;
    /** Mirror the production port cleanup boundary. */
    close() {}
  },
}));

const page = {
  items: [],
  total: 0,
  limit: 50,
  offset: 0,
  taskCount: 1,
  nearestIncompleteRound: null,
  incompleteRoundTotal: 0,
  incompleteRoundOffset: 0,
  scoresUpdating: false,
  scoresStale: false,
};

/** The two reads the hook makes with `allCompleted` set: the completed snapshot and the progress page. */
function reads() {
  return {
    completed: vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(page),
    progress: vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page),
  };
}

/** The hook as `benchmarks-index` mounts it. */
function Leaderboard({ enabled = true }: { enabled?: boolean }) {
  useDatasetLeaderboard("dataset-1", "dev-contributor", enabled, {}, true);
  return null;
}

/** Mount the hook under the app's cache wrapper and live stream, with the app's query defaults. */
function mount(enabled = true) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } },
  });
  const rendered = render(
    <LiveQueryProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false }}>
        <BenchmarkCacheProvider><Leaderboard enabled={enabled} /></BenchmarkCacheProvider>
      </IdentityProvider>
    </LiveQueryProvider>,
  );
  return { client, ...rendered };
}

beforeEach(() => {
  installFakeEventSource();
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("BroadcastChannel", undefined);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
});

it("reads neither section again when the window regains focus on stale results", async () => {
  const { completed, progress } = reads();
  const { client } = mount();
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  expect(completed).toHaveBeenCalledTimes(1);
  for (const query of client.getQueryCache().findAll()) query.setState({ dataUpdatedAt: Date.now() - 120_000 });

  await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
  await act(async () => { await Promise.resolve(); });

  expect(completed).toHaveBeenCalledTimes(1);
  expect(progress).toHaveBeenCalledTimes(1);
});

it("reads both sections again when the dataset's rounds header is built", async () => {
  const { completed, progress } = reads();
  mount();
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  expect(streamSubjects()).toEqual(["leaderboard:dataset-1"]);
  expect(completed).toHaveBeenCalledTimes(1);
  expect(progress).toHaveBeenCalledTimes(1);

  cacheClear.mockClear();
  await act(async () => { emitChange(["leaderboard:dataset-1"]); });

  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  // One event is one cache pass and one read of each section: let any further pass land, then count.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
  expect(completed).toHaveBeenCalledTimes(2);
  expect(progress).toHaveBeenCalledTimes(2);
  expect(cacheClear, "RED-WITNESS one cache pass per event").toHaveBeenCalledTimes(1);
});

it("hears no rounds header while the hook is disabled", async () => {
  const { completed } = reads();
  mount(false);
  await act(async () => { await Promise.resolve(); });

  expect(completed).not.toHaveBeenCalled();
  expect(streamSubjects()).toEqual([]);
});
