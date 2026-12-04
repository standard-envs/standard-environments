import { QueryClient, focusManager } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { IdentityProvider } from "@/lib/identity";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import * as datasetApi from "./dataset-client";
import { useDatasetLeaderboard } from "./hooks";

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

/** Show the merged page's Building state for the read-order test. */
function VisibleLeaderboard() {
  const data = useDatasetLeaderboard("dataset-1", "dev-contributor", true, {}, true).data;
  return <p>{data?.building ? "building" : "ready"}</p>;
}

/** Mount the hook under the app's live stream, with the app's query defaults
 *  except `retry`, which a test passes when it counts attempts. */
function mount(enabled = true, retries: { retry?: number; retryDelay?: number } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false, ...retries } },
  });
  const rendered = render(
    <LiveQueryProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false }}>
        <Leaderboard enabled={enabled} />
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

  await act(async () => { emitChange(["leaderboard:dataset-1"]); });

  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  // One event is one cache pass and one read of each section: let any further pass land, then count.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
  expect(completed).toHaveBeenCalledTimes(2);
  expect(progress).toHaveBeenCalledTimes(2);
});

it("sends the completed re-read after one failed progress refresh, without waiting for a second attempt", async () => {
  const { completed, progress } = reads();
  // The app's one retry, delayed past the test, so a second attempt would hold the next re-read.
  const { client } = mount(true, { retry: 1, retryDelay: 60_000 });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  let fail!: (error: Error) => void;
  progress.mockImplementationOnce(() => new Promise((_, reject) => { fail = reject; }));
  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  // A second event lands while that progress read is still in flight.
  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  expect(completed).toHaveBeenCalledTimes(2);
  await act(async () => { fail(new Error("progress failed")); });

  await waitFor(() => expect(completed, "RED-WITNESS completed re-read held behind a progress retry").toHaveBeenCalledTimes(3));
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(3));
});

it("still tries the progress section twice on a first load", async () => {
  const { progress } = reads();
  progress.mockRejectedValueOnce(new Error("progress failed"));
  const { client } = mount(true, { retry: 1, retryDelay: 0 });

  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(progress).toHaveBeenCalledTimes(2);
});

it("asks the progress section once on a re-read after a failed first load", async () => {
  const { progress } = reads();
  progress.mockRejectedValue(new Error("progress failed"));
  const { client } = mount(true, { retry: 1, retryDelay: 0 });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  await waitFor(() => expect(progress.mock.calls.length).toBeGreaterThan(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  expect(progress, "RED-WITNESS a re-read after a failed first load tries once").toHaveBeenCalledTimes(3);
});

it("asks once on a re-read queued behind the first load, before the page renders its answer", async () => {
  const { progress } = reads();
  let answer!: (value: typeof page) => void;
  progress.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  progress.mockRejectedValue(new Error("progress failed"));
  const { client } = mount(true, { retry: 1, retryDelay: 0 });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));

  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  expect(progress).toHaveBeenCalledTimes(1);
  await act(async () => { answer(page); });
  await waitFor(() => expect(progress.mock.calls.length).toBeGreaterThan(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  expect(progress, "RED-WITNESS a queued re-read tries once").toHaveBeenCalledTimes(2);
});

it("keeps a current Building progress answer while a completed refetch is pending", async () => {
  const completed = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue({ ...page, building: false });
  const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...page, building: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  render(<LiveQueryProvider client={client}><IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false }}><VisibleLeaderboard /></IdentityProvider></LiveQueryProvider>);
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  expect(await screen.findByText("building")).toBeVisible();
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof datasetApi.fetchAllDatasetLeaderboard>>>();
  completed.mockReturnValueOnce(pending.promise);
  await act(async () => { void client.refetchQueries({ queryKey: ["datasets", "dev-contributor", "dataset-1", "leaderboard", "snapshot"] }); });
  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  expect(screen.getByText("building"), "BUILDING_WHILE_COMPLETED_PENDING").toBeVisible();
  await act(async () => { pending.resolve({ ...page, building: false, total: 1 }); });
  await waitFor(() => expect(screen.getByText("ready")).toBeVisible());
});

it("hears no rounds header while the hook is disabled", async () => {
  const { completed } = reads();
  mount(false);
  await act(async () => { await Promise.resolve(); });

  expect(completed).not.toHaveBeenCalled();
  expect(streamSubjects()).toEqual([]);
});
