import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMPTY_SEARCH_FILTER_STATE } from "@/components/search/types";
import { LiveEventsProvider } from "@/lib/live-events";
import { emitChange, FakeSource, installFakeEventSource, markReady } from "@/lib/live-events.test-support";

import * as client from "./search-v2-client";
import { RankedSearchError, type BenchmarkHit, type RankedPage, type TaskHit } from "./search-v2-client";
import { useRankedBenchmarkSearch, useRankedTaskSearch } from "./search-v2-hooks";
import type { RankedUrlState } from "./search-v2-url";

const REVISION = {
  binding: { manifest_digest: "sha256:rev1", content_generation: 3, access_generation: 4 },
  rebuild_reason: null,
} as const;

/** Build one ranked benchmark page fixture. */
function benchmarkPage(
  ids: readonly string[],
  nextCursor: string | null = null,
  total = ids.length,
): RankedPage<BenchmarkHit> {
  return {
    items: ids.map(
      /** Convert one dataset ID into a minimal BenchmarkHit fixture. */
      (dataset_id) => ({
        dataset_id,
        matching_task_count: 5,
        visible_member_count: 10,
        reason: { kind: "exact" as const, fields: ["name"] },
        empirical_metrics: null,
      }),
    ),
    total,
    facets: { domains: { finance_accounting: total }, capabilities: { tool_api_use: total } },
    revision: REVISION,
    next_cursor: nextCursor,
  };
}

/** Build one ranked task page fixture. */
function taskPage(ids: readonly string[], nextCursor: string | null = null): RankedPage<TaskHit> {
  return {
    items: ids.map(
      /** Convert one task ID into a minimal TaskHit fixture. */
      (task_id) => ({
        task_id,
        digest: "sha256:task",
        score: 2.5,
        reason: { kind: "task" as const, fields: ["title"] },
        runtime: null,
        empirical_metrics: null,
        name: "task-name",
        title: "Task title",
        apps: ["slack"],
        mcps: [],
        declared_difficulty: "easy",
        benchmark_id: "11111111-1111-4111-8111-111111111111",
        benchmark_name: "acme/suite",
      }),
    ),
    total: ids.length,
    facets: { apps: { slack: ids.length } },
    revision: REVISION,
    next_cursor: nextCursor,
  };
}

/** Build a QueryClient + LiveEventsProvider wrapper for hook tests. */
function createWrapper() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <LiveEventsProvider>{children}</LiveEventsProvider>
    </QueryClientProvider>
  );
  return { queryClient, Wrapper };
}

const FINANCE_STATE: RankedUrlState = {
  q: "finance",
  filters: EMPTY_SEARCH_FILTER_STATE,
  datasetId: null,
};

beforeEach(() => {
  installFakeEventSource();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("useRankedBenchmarkSearch and useRankedTaskSearch", () => {
  it("paginates benchmarks via next_cursor and flattens pages", async () => {
    const search = vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-2", 2))
      .mockResolvedValueOnce(benchmarkPage(["22222222-2222-4222-8222-222222222222"], null, 2));
    const { Wrapper } = createWrapper();
    const { result } = renderHook(
      /** Subscribe to paginated benchmark search. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(result.current.hasNextPage).toBe(true);
    expect(result.current.total).toBe(2);

    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.items).toHaveLength(2));
    expect(result.current.items.map((item) => item.dataset_id)).toEqual([
      "11111111-1111-4111-8111-111111111111",
      "22222222-2222-4222-8222-222222222222",
    ]);
    expect(result.current.hasNextPage).toBe(false);
    expect(search).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ q: "finance", cursor: "cur-2", limit: 50 }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("subscribes to search_v2 SSE and refreshes without polling when woken", async () => {
    const search = vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"]))
      .mockResolvedValueOnce(benchmarkPage(["22222222-2222-4222-8222-222222222222"]));
    const { Wrapper } = createWrapper();
    const { result } = renderHook(
      /** Subscribe to SSE-backed benchmark search. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    await waitFor(() => expect(FakeSource.instances).toHaveLength(1));
    expect(FakeSource.instances[0]!.url).toContain("s=search_v2");
    act(() => { markReady(); });
    act(() => { emitChange(["search_v2"]); });

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("22222222-2222-4222-8222-222222222222"));
    expect(search.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("resets once to page 1 on 400 invalid_cursor and makes no call when disabled", async () => {
    const invalid = new RankedSearchError("Invalid cursor", 400, "invalid_cursor");
    const search = vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-bad", 2))
      .mockRejectedValueOnce(invalid)
      .mockResolvedValueOnce(benchmarkPage(["55555555-5555-4555-8555-555555555555"], null, 1));
    const { Wrapper } = createWrapper();
    const disabled = renderHook(
      /** Confirm disabled hook makes no ranked search request. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, false),
      { wrapper: Wrapper },
    );
    expect(search).not.toHaveBeenCalled();
    disabled.unmount();

    const active = renderHook(
      /** Confirm 400 invalid_cursor resets to page 1 with cursorResetNotice. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: createWrapper().Wrapper },
    );
    await waitFor(() => expect(active.result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    await act(async () => { await active.result.current.fetchNextPage(); });
    await waitFor(() => expect(active.result.current.items[0]?.dataset_id).toBe("55555555-5555-4555-8555-555555555555"));
    expect(active.result.current.cursorResetNotice).toBe(true);
    expect(search).toHaveBeenCalledTimes(3);
  });

  it("resets once to page 1 with cursorResetNotice on 409 stale_cursor and does not loop on a second 409", async () => {
    const stale = new RankedSearchError("Stale cursor", 409, "stale_cursor");
    const search = vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-2", 2))
      .mockRejectedValueOnce(stale)
      .mockResolvedValueOnce(benchmarkPage(["33333333-3333-4333-8333-333333333333"], "cur-3", 2))
      .mockRejectedValueOnce(stale);
    const { Wrapper } = createWrapper();
    const { result } = renderHook(
      /** Exercise cursor reset bounding on 409 stale_cursor. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("33333333-3333-4333-8333-333333333333"));
    expect(result.current.cursorResetNotice).toBe(true);
    expect(search).toHaveBeenCalledTimes(3);

    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.error).toBe(stale));
    expect(search).toHaveBeenCalledTimes(4);
  });

  it("rearms stale-cursor recovery when page 1 reloads on a new revision and clears cursorResetNotice on user action or dismiss", async () => {
    const stale = new RankedSearchError("Stale cursor", 409, "stale_cursor");
    const rev2 = { binding: { manifest_digest: "sha256:rev2", content_generation: 4, access_generation: 4 }, rebuild_reason: null } as const;
    const rev3 = { binding: { manifest_digest: "sha256:rev3", content_generation: 5, access_generation: 4 }, rebuild_reason: null } as const;
    vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-r1", 2))
      .mockRejectedValueOnce(stale)
      .mockResolvedValueOnce({ ...benchmarkPage(["22222222-2222-4222-8222-222222222222"], "cur-r2", 2), revision: rev2 })
      .mockRejectedValueOnce(stale)
      .mockResolvedValueOnce({ ...benchmarkPage(["33333333-3333-4333-8333-333333333333"], null, 1), revision: rev3 });
    const { Wrapper } = createWrapper();
    const { result } = renderHook(
      /** Verify independent staleness across revisions recovers and notice clears cleanly. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("22222222-2222-4222-8222-222222222222"));
    expect(result.current.cursorResetNotice).toBe(true);

    act(() => { result.current.dismissCursorResetNotice(); });
    expect(result.current.cursorResetNotice).toBe(false);

    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("33333333-3333-4333-8333-333333333333"));
    expect(result.current.cursorResetNotice).toBe(true);
    expect(result.current.error).toBeNull();
  });

  it("scopes cursor recovery strictly to the active query so switching away clears prior state", async () => {
    const stale = new RankedSearchError("Stale cursor", 409, "stale_cursor");
    const healthState: RankedUrlState = { q: "health", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null };
    vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-a1", 2))
      .mockRejectedValueOnce(stale)
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-a2", 2))
      .mockResolvedValueOnce(benchmarkPage(["22222222-2222-4222-8222-222222222222"], null, 1))
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"], "cur-a3", 2))
      .mockRejectedValueOnce(stale)
      .mockResolvedValueOnce(benchmarkPage(["33333333-3333-4333-8333-333333333333"], null, 1));
    const { Wrapper } = createWrapper();
    const { result, rerender } = renderHook(
      /** Exercise active-query recovery eviction across query key switches. */
      ({ state }: { state: RankedUrlState }) => useRankedBenchmarkSearch("user-1", state, true),
      { initialProps: { state: FINANCE_STATE }, wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.cursorResetNotice).toBe(true));

    rerender({ state: healthState });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("22222222-2222-4222-8222-222222222222"));
    expect(result.current.cursorResetNotice).toBe(false);

    rerender({ state: FINANCE_STATE });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    expect(result.current.cursorResetNotice).toBe(false);

    await act(async () => { await result.current.fetchNextPage(); });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("33333333-3333-4333-8333-333333333333"));
    expect(result.current.cursorResetNotice).toBe(true);
    expect(result.current.error).toBeNull();
  });

  it("marks 503 search_unavailable and clears retained items on 401 unauthorized", async () => {
    const unavailable = new RankedSearchError("Index reloading", 503, "search_unavailable");
    vi.spyOn(client, "searchBenchmarks").mockRejectedValueOnce(unavailable);
    const { Wrapper } = createWrapper();
    const first = renderHook(
      /** Verify 503 search_unavailable classification. */ () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(first.result.current.isUnavailable).toBe(true));
    first.unmount();

    const unauthorized = new RankedSearchError("Session expired", 401, "unauthorized");
    vi.spyOn(client, "searchTasks")
      .mockResolvedValueOnce(taskPage(["44444444-4444-4444-8444-444444444444"]))
      .mockRejectedValueOnce(unauthorized);
    const taskState: RankedUrlState = { q: "slack", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: "ds-1" };
    const second = renderHook(
      /** Verify 401 unauthorized clears previously loaded task hits. */ () => useRankedTaskSearch("user-1", taskState, true),
      { wrapper: createWrapper().Wrapper },
    );
    await waitFor(() => expect(second.result.current.items).toHaveLength(1));
    await act(async () => { await second.result.current.refetch(); });
    await waitFor(() => expect(second.result.current.isUnauthorized).toBe(true));
    expect(second.result.current.items).toEqual([]);
    expect(second.result.current.data).toBeUndefined();
  });

  it("retains isUnavailable during a pending 503 retry and clears it on success or a different error", async () => {
    const unavailable = new RankedSearchError("Index reloading", 503, "search_unavailable");
    let resolveRetry!: (value: RankedPage<BenchmarkHit>) => void;
    vi.spyOn(client, "searchBenchmarks")
      .mockRejectedValueOnce(unavailable)
      .mockImplementationOnce(() => new Promise((resolve) => { resolveRetry = resolve; }));
    const { Wrapper } = createWrapper();
    const { result } = renderHook(
      /** Verify 503 unavailable state stays latched while a refetch is in flight. */
      () => useRankedBenchmarkSearch("user-1", FINANCE_STATE, true),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isUnavailable).toBe(true));
    let pendingRefetch!: Promise<unknown>;
    act(() => { pendingRefetch = result.current.refetch(); });
    await waitFor(() => expect(resolveRetry).toBeDefined());
    expect(result.current.isFetching).toBe(true);
    expect(result.current.isUnavailable).toBe(true);

    await act(async () => {
      resolveRetry(benchmarkPage(["11111111-1111-4111-8111-111111111111"]));
      await pendingRefetch;
    });
    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(result.current.isUnavailable).toBe(false);

    let rejectRetry!: (error: Error) => void;
    vi.spyOn(client, "searchBenchmarks")
      .mockRejectedValueOnce(unavailable)
      .mockImplementationOnce(() => new Promise((_, reject) => { rejectRetry = reject; }));
    const second = renderHook(
      /** Verify a non-503 error (401) clears the retained 503 unavailable latch. */
      () => useRankedBenchmarkSearch("user-2", FINANCE_STATE, true),
      { wrapper: createWrapper().Wrapper },
    );
    await waitFor(() => expect(second.result.current.isUnavailable).toBe(true));
    let secondRefetch!: Promise<unknown>;
    act(() => { secondRefetch = second.result.current.refetch(); });
    await waitFor(() => expect(rejectRetry).toBeDefined());
    expect(second.result.current.isUnavailable).toBe(true);

    await act(async () => {
      rejectRetry(new RankedSearchError("Session expired", 401, "unauthorized"));
      await secondRefetch;
    });
    await waitFor(() => expect(second.result.current.isUnauthorized).toBe(true));
    expect(second.result.current.isUnavailable).toBe(false);
  });

  it("forwards omitDisplayMetrics for signed-in callers, keeps loaded pages on Zero connect, and refetches metrics in place on disconnect", async () => {
    const search = vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"]))
      .mockResolvedValueOnce(benchmarkPage(["22222222-2222-4222-8222-222222222222"]))
      .mockResolvedValueOnce(benchmarkPage(["33333333-3333-4333-8333-333333333333"]));
    const { Wrapper } = createWrapper();
    const { result, rerender } = renderHook(
      /** Toggle omitDisplayMetrics across Zero connect/disconnect and viewer sign-out. */
      ({ userId, omit }: { userId: string; omit: boolean }) =>
        useRankedBenchmarkSearch(userId, FINANCE_STATE, true, omit),
      { initialProps: { userId: "user-1", omit: true }, wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    expect(search).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ q: "finance", omitDisplayMetrics: true }),
      expect.any(Object),
    );

    // Zero disconnects after an omitted fetch: refetch full metrics in place without clearing items first.
    rerender({ userId: "user-1", omit: false });
    expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111");
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("22222222-2222-4222-8222-222222222222"));
    expect(search.mock.calls[1]![0]).not.toHaveProperty("omitDisplayMetrics", true);

    // Zero reconnects after a full fetch: keep loaded results without a redundant refetch.
    rerender({ userId: "user-1", omit: true });
    expect(result.current.items[0]?.dataset_id).toBe("22222222-2222-4222-8222-222222222222");
    expect(search).toHaveBeenCalledTimes(2);

    // Anonymous viewer never sends omitDisplayMetrics even if omit=true is passed.
    rerender({ userId: "", omit: true });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("33333333-3333-4333-8333-333333333333"));
    expect(search.mock.calls[2]![0]).not.toHaveProperty("omitDisplayMetrics", true);
  });

  it("refetches full metrics when returning to a cached omitted query after Zero disconnects", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000, gcTime: 60_000 } } });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <LiveEventsProvider>{children}</LiveEventsProvider>
      </QueryClientProvider>
    );
    const healthState: RankedUrlState = { q: "health", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null };
    const search = vi.spyOn(client, "searchBenchmarks")
      .mockResolvedValueOnce(benchmarkPage(["11111111-1111-4111-8111-111111111111"]))
      .mockResolvedValueOnce(benchmarkPage(["22222222-2222-4222-8222-222222222222"]))
      .mockResolvedValueOnce(benchmarkPage(["33333333-3333-4333-8333-333333333333"]));

    const { result, rerender } = renderHook(
      /** Switch A -> B while connected, disconnect Zero, then return to cached A within staleTime. */
      ({ state, omit }: { state: RankedUrlState; omit: boolean }) =>
        useRankedBenchmarkSearch("user-1", state, true, omit),
      { initialProps: { state: FINANCE_STATE, omit: true }, wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("11111111-1111-4111-8111-111111111111"));
    expect(search).toHaveBeenNthCalledWith(1, expect.objectContaining({ q: "finance", omitDisplayMetrics: true }), expect.any(Object));

    rerender({ state: healthState, omit: true });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("22222222-2222-4222-8222-222222222222"));

    // Return to fresh cached query A after Zero disconnected: must refetch full metrics without omitDisplayMetrics.
    rerender({ state: FINANCE_STATE, omit: false });
    await waitFor(() => expect(result.current.items[0]?.dataset_id).toBe("33333333-3333-4333-8333-333333333333"));
    expect(search).toHaveBeenCalledTimes(3);
    expect(search.mock.calls[2]![0]).not.toHaveProperty("omitDisplayMetrics", true);
  });
});
