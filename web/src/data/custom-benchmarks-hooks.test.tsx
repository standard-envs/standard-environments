import { focusManager, onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import * as roundsApi from "./custom-benchmark-rounds-client";
import * as customBenchmarksApi from "./custom-benchmarks-client";
import {
  customBenchmarkKeys,
  useBehindForksSummary,
  useCommunityBenchmarks,
  useCustomBenchmark,
  useCustomBenchmarkRounds,
  useTaxonomyRegistry,
} from "./custom-benchmarks-hooks";
import { customBenchmark } from "./custom-benchmarks.test-support";

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
});

// Code review, PR 576: a registry cached forever kept a pre-deploy form sending
// keys the API no longer accepts until the whole page was reloaded.
it("lets the taxonomy registry go stale so a later deploy's registry is read", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  const fetchRegistry = vi
    .spyOn(customBenchmarksApi, "fetchTaxonomyRegistry")
    .mockResolvedValue({ version: "v1", axes: [] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const first = renderHook(() => useTaxonomyRegistry(), { wrapper: Wrapper });
  await waitFor(() => expect(fetchRegistry).toHaveBeenCalledTimes(1));
  first.unmount();

  // The form is reopened an hour later, after a deploy.
  vi.setSystemTime(Date.now() + 60 * 60_000);
  renderHook(() => useTaxonomyRegistry(), { wrapper: Wrapper });
  await waitFor(() => expect(fetchRegistry).toHaveBeenCalledTimes(2));
});

// Code review, PR 1140: rounds read while their projection was queued said "updating"
// and stopped re-reading, so the banner and the old scores stayed until a reload.
it.each([
  [true, ["scores", "user_runs:dev-contributor"]],
  [false, ["scores", "user_runs:dev-contributor"]],
])("re-reads rounds when stored scores commit, updating or not (%s)", async (updating, subjects) => {
  vi.useFakeTimers();
  installFakeEventSource();
  const fetch = vi.spyOn(roundsApi, "fetchCustomBenchmarkRounds").mockResolvedValue({
    items: [],
    total: 0,
    unattributedFailures: new Map(),
    scoresUpdating: updating,
    scoresStale: false,
  });
  const { Wrapper } = liveWrapper();
  const mounted = renderHook(() => useCustomBenchmarkRounds("dev-contributor", "b-1"), {
    wrapper: Wrapper,
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(streamSubjects()).toEqual(subjects);
  await act(async () => { emitChange([subjects[0]]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  mounted.unmount();
  vi.unstubAllGlobals();
});

// Code review, PR 1498: another account's open Community page missed a publish or
// unpublish until it was opened again.
it("re-reads the Community list when a published benchmark changes", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  const fetch = vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([]);
  const { Wrapper } = liveWrapper();
  const mounted = renderHook(() => useCommunityBenchmarks("dev-lab"), { wrapper: Wrapper });
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(streamSubjects()).toEqual(["community"]);
  await act(async () => { emitChange(["community"]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  mounted.unmount();
  vi.unstubAllGlobals();
});

it("refreshes the summary with the existing behind-list and benchmark invalidations", async () => {
  const fetch = vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(true);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provides this test's invalidation scope. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  const mounted = renderHook(() => useBehindForksSummary("owner", "bench-1", true), { wrapper: Wrapper });
  await waitFor(() => expect(mounted.result.current.data).toBe(true));
  await act(async () => { await client.invalidateQueries({ queryKey: customBenchmarkKeys.behindForks("owner", "bench-1") }); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { await client.invalidateQueries({ queryKey: customBenchmarkKeys.all("owner") }); });
  expect(fetch).toHaveBeenCalledTimes(3);
  mounted.unmount();
});

/** Mounts `useCustomBenchmark` over a real query cache, with the benchmark read answered at once. */
function mountDetail(epoch: number) {
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(customBenchmark({}));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provides this test's query cache. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  const hook = renderHook(({ at }) => useCustomBenchmark("alice", "benchmark-1", at), { wrapper: Wrapper, initialProps: { at: epoch } });
  return { read, hook };
}

// A mount on an infinite epoch is not a boundary read, so the first finite boundary after it still reads.
it("reads the benchmark again at the first finite boundary after mounting on an infinite one", async () => {
  const { read, hook } = mountDetail(Infinity);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  hook.rerender({ at: 5 });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
});

// While the replica is away, a stale benchmark is not read over REST when the window regains focus.
it("re-reads a stale benchmark when the window regains focus, but not while the replica is away", async () => {
  const { read, hook } = mountDetail(5);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  hook.rerender({ at: Infinity });
  await act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(read).toHaveBeenCalledTimes(2);
});

// Nor when the browser reconnects, which TanStack Query treats as its own trigger beside focus.
it("re-reads a stale benchmark when the browser reconnects, but not while the replica is away", async () => {
  const { read, hook } = mountDetail(5);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  await act(async () => { onlineManager.setOnline(false); onlineManager.setOnline(true); });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  hook.rerender({ at: Infinity });
  await act(async () => {
    onlineManager.setOnline(false);
    onlineManager.setOnline(true);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(read).toHaveBeenCalledTimes(2);
});

it("reads the benchmark once when it mounts on a finite boundary, and again only when that moves forward", async () => {
  const { read, hook } = mountDetail(5);
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  hook.rerender({ at: 5 });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(read).toHaveBeenCalledTimes(1);
  hook.rerender({ at: 6 });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
});
