import { focusManager, onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CustomBenchmarkRounds } from "@/components/custom-benchmark-rounds";
import { useLiveSubjects } from "@/lib/live-events";
import { emitChange, FakeSource, installFakeEventSource, LiveQueryProvider, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";
import { roundWire, roundsPageWire } from "./custom-benchmark-rounds.test-support";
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
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
});

it("serves the bundled taxonomy registry without calling GET /custom-benchmarks/taxonomy", /** Assert bundled taxonomy returns synchronously without REST fetch. */ () => {
  const fetchRegistry = vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry");
  const { result } = renderHook(
    /** Invoke `useTaxonomyRegistry` under test. */
    () => useTaxonomyRegistry(),
  );
  expect(result.current.data).toEqual(BUNDLED_TAXONOMY_REGISTRY);
  expect(result.current.isLoading).toBe(false);
  expect(fetchRegistry).not.toHaveBeenCalled();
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

describe("Run scores opening", /** Drive real query and stream events with controlled HTTP replies. */ () => {
  const subjects = ["scores", "user_runs:dev-contributor"];
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";

  beforeEach(/** Hold the startup deadline and query notifications. */ () => {
    vi.useFakeTimers({ toFake: ["Date", "performance", "setTimeout", "clearTimeout"] });
    installFakeEventSource();
  });
  afterEach(/** Restore the browser transports. */ () => { vi.unstubAllGlobals(); });

  /** Deliver a stream event and flush the query notifications it schedules. */
  async function step(event?: () => void, ms = 1) {
    await act(/** Apply the event. */ async () => { event?.(); });
    await act(/** Deliver pending observer updates. */ async () => { await vi.advanceTimersByTimeAsync(ms); });
  }

  /** Keep the tab mounted while responses and permissions change. */
  function openScores(client = createQueryClient(), live = true) {
    const replies: Array<(response: Response) => void> = [];
    vi.stubGlobal("fetch", /** Defer each rounds read separately. */ () => new Promise<Response>(
      /** Record this request in arrival order. */ (resolve) => { replies.push(resolve); },
    ));
    const scores = <CustomBenchmarkRounds devUserId="dev-contributor" benchmarkId={benchmarkId} />;
    const view = render(live ? <LiveQueryProvider client={client}>{scores}</LiveQueryProvider>
      : <QueryClientProvider client={client}>{scores}</QueryClientProvider>);
    /** Deliver a page whose first score identifies the read, or an empty page. */
    const answer = (index: number, score?: number) => step(/** Finish the chosen request. */ () => {
      replies[index](Response.json(roundsPageWire(score === undefined ? [] : [roundWire({ score })])));
    });
    return { client, replies, answer, unmount: view.unmount };
  }

  it("reads once after both subjects settle and shows loading while idle", /** Ready alone must not queue GET2. */ async () => {
    const { replies, answer } = openScores();
    await step();
    expect(streamSubjects()).toEqual(subjects);
    expect(screen.getByText("loading…")).toBeVisible();
    const beforeReady = replies.length;
    await step(markReady);
    await answer(0, 0.321);
    expect(replies).toHaveLength(1);
    expect(beforeReady).toBe(0);
    expect(screen.getByText(/0\.321/)).toBeVisible();
  });

  it.each(subjects)("waits for the wider stream when it already hears %s", /** The other subject needs coverage too. */ async (heard) => {
    const { Wrapper } = liveWrapper();
    const fetch = vi.spyOn(roundsApi, "fetchCustomBenchmarkRounds").mockResolvedValue({
      items: [], total: 0, unattributedFailures: new Map(), scoresUpdating: false, scoresStale: false,
    });
    /** Keep a subscription open across a tab switch. */
    function Page({ show }: { show: boolean }) {
      useLiveSubjects([heard], ["neighbor"]);
      return show ? <CustomBenchmarkRounds devUserId="dev-contributor" benchmarkId={benchmarkId} /> : null;
    }
    const view = render(<Page show={false} />, { wrapper: Wrapper });
    await step();
    expect(streamSubjects()).toEqual([heard]);
    await step(markReady);
    view.rerender(<Page show />);
    await step();
    expect(streamSubjects()).toEqual(subjects);
    expect(fetch).not.toHaveBeenCalled();
    await step(markReady);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each(subjects)("follows a %s change during the first read", /** Coalesce a burst without losing the committed result. */ async (subject) => {
    const { replies, answer } = openScores();
    await step();
    await step(markReady);
    await step(/** Change this subject during GET1. */ () => { emitChange([subject]); emitChange([subject]); });
    expect(replies).toHaveLength(1);
    await answer(0);
    expect(replies).toHaveLength(2);
    await answer(1, 0.654);
    expect(screen.getByText(/0\.654/)).toBeVisible();
    expect(replies).toHaveLength(2);
  });

  it("shares one deadline and catches up when late readiness covers the gap", /** No subject gets a separate wait. */ async () => {
    const timer = vi.spyOn(globalThis, "setTimeout");
    const { replies, answer } = openScores();
    await step(undefined, 999);
    expect(replies).toHaveLength(0);
    expect(timer.mock.calls.filter(/** Count startup deadlines. */ ([, delay]) => delay === 1000)).toHaveLength(1);
    await step();
    expect(replies).toHaveLength(1);
    await step(markReady);
    await answer(0, 0.123);
    await answer(1, 0.456);
    expect(screen.getByText(/0\.456/)).toBeVisible();
  });

  it.each(subjects)("catches up after a limited ready heard only %s", /** An omitted subject may become available later. */ async (heard) => {
    const { replies, answer } = openScores();
    await step();
    await step(/** Admit just one subject. */ () => FakeSource.instances[0].emit("ready", JSON.stringify([heard])));
    await answer(0, 0.123);
    expect(replies).toHaveLength(1);
    await step(markReady);
    await answer(1, 0.456);
    expect(screen.getByText(/0\.456/)).toBeVisible();
  });

  it("applies changes buffered across handover before releasing the first read", /** Wait for both sides of the handover. */ async () => {
    const { replies, answer } = openScores();
    await step();
    const original = FakeSource.instances[0];
    await step(/** Start a token handover before the first ready. */ () => {
      original.emit("stream", "11111111-1111-4111-8111-111111111111");
      original.emit("expiring", "10000");
    });
    await step(markReady);
    await step(/** Buffer a score change on the replacement. */ () => emitChange(["scores"]));
    expect(replies).toHaveLength(0);
    await step(/** Let the replacement take ownership. */ () => original.emit("end"));
    expect(replies).toHaveLength(1);
    await step(/** Change a run after the first read starts. */ () => emitChange(["user_runs:dev-contributor"]));
    await answer(0, 0.321);
    await answer(1, 0.654);
    expect(screen.getByText(/0\.654/)).toBeVisible();
    expect(replies).toHaveLength(2);
  });

  it("replays a buffered change when handover spans the initial GET", /** A replacement's queued event survives the old stream. */ async () => {
    const { replies, answer } = openScores();
    await step();
    const original = FakeSource.instances[0];
    await step(markReady);
    await step(/** Start a replacement while the read is pending. */ () => {
      original.emit("stream", "11111111-1111-4111-8111-111111111111");
      original.emit("expiring", "10000");
    });
    await step(markReady);
    await step(/** Deliver the change through the replacement. */ () => emitChange(["scores"]));
    await answer(0, 0.321);
    expect(replies).toHaveLength(1);
    await step(/** Drain the old stream. */ () => original.emit("end"));
    await answer(1, 0.654);
    expect(screen.getByText(/0\.654/)).toBeVisible();
    expect(replies).toHaveLength(2);
  });

  it("reads through stream failure and drops prior rows on a refused reconnect", /** A revoked page cannot keep its old scores. */ async () => {
    const { client, replies, answer } = openScores();
    await step();
    const stream = FakeSource.instances[0];
    await step(/** Drop the stream before ready. */ () => { stream.readyState = 0; stream.onerror?.(); });
    await answer(0, 0.321);
    expect(screen.getByText(/0\.321/)).toBeVisible();
    await step(markReady);
    await step(/** Refuse the reconnect read. */ () => replies[1](Response.json({ detail: "Access lost" }, { status: 403 })));
    expect(screen.getByRole("alert")).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
    expect(client.getQueryData(customBenchmarkKeys.rounds("dev-contributor", benchmarkId))).toBeUndefined();
    await step(/** A refusal is final on heartbeat. */ () => stream.emit("heartbeat"));
    expect(replies).toHaveLength(2);
  });

  it("keeps a warm remount visible and refreshes on ready and resync", /** Restore cached results until the gap is covered. */ async () => {
    const initial = openScores(createQueryClient(), false);
    await initial.answer(0, 0.321);
    initial.unmount();
    const { replies, answer } = openScores(initial.client);
    await step();
    expect(screen.getByText(/0\.321/)).toBeVisible();
    expect(replies).toHaveLength(0);
    await step(markReady);
    await answer(0, 0.654);
    expect(screen.getByText(/0\.654/)).toBeVisible();
    await step(/** Cover a gap announced by the server. */ () => FakeSource.instances[0].emit("resync"));
    await answer(1, 0.987);
    expect(screen.getByText(/0\.987/)).toBeVisible();
  });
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
