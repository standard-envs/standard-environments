import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as datasetApi from "./dataset-client";
import { useInfiniteOwnTaskRows } from "./hooks";

/** A task version returned by the caller's listing. */
function task(index: number): datasetApi.CorpusTask {
  return {
    id: `task-${index}`, org: "team", contributorId: "creator", name: `task-${index}`,
    title: `Task ${index}`, domain: null, category: null, difficulty: null,
    state: "accepted", version: 1, digest: `sha256:${"a".repeat(64)}`,
    tags: [], appSlugs: [], createdAt: "2026-10-17T12:00:00Z", provenance: "contributed",
  };
}

/** Give every case a separate cache with retries disabled. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  /** Provide the case's query cache to the hook. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  return { client, Wrapper };
}

afterEach(() => vi.restoreAllMocks());

/** Offset drift between requests may repeat a version, but never renders it twice. */
it("deduplicates appended versions while retaining server offsets and request bounds", async () => {
  const fetch = vi.spyOn(datasetApi, "fetchOwnTaskPage").mockImplementation(async (query) => ({
    items: query.offset === 0 ? [task(0), task(1)] : [task(1), task(2)],
    offset: query.offset, limit: query.limit, total: 4,
  }));
  const { Wrapper } = wrapper();
  const { result } = renderHook(() => useInfiniteOwnTaskRows("creator", 2, { provenance: "contributed" }), { wrapper: Wrapper });
  await waitFor(() => expect(result.current.data?.items).toHaveLength(2));
  await act(async () => { await result.current.fetchNextPage({ cancelRefetch: false }); });

  await waitFor(() => expect(result.current.data?.items.map((row) => row.id)).toEqual(["task-0", "task-1", "task-2"]));
  expect(result.current.hasNextPage).toBe(false);
  expect(fetch.mock.calls.map(([query]) => [query.offset, query.limit])).toEqual([[0, 2], [2, 2]]);
});

/** An empty response terminates continuation even if the total has drifted. */
it("stops after an empty page instead of repeatedly requesting the same range", async () => {
  const fetch = vi.spyOn(datasetApi, "fetchOwnTaskPage").mockImplementation(async (query) => ({
    items: query.offset === 0 ? [task(0), task(1)] : [],
    offset: query.offset, limit: query.limit, total: 4,
  }));
  const { Wrapper } = wrapper();
  const { result } = renderHook(() => useInfiniteOwnTaskRows("creator", 2, { provenance: "contributed" }), { wrapper: Wrapper });
  await waitFor(() => expect(result.current.hasNextPage).toBe(true));
  await act(async () => { await result.current.fetchNextPage({ cancelRefetch: false }); });
  await waitFor(() => expect(result.current.hasNextPage).toBe(false));
  await act(async () => { await result.current.fetchNextPage({ cancelRefetch: false }); });

  expect(result.current.hasNextPage).toBe(false);
  expect(result.current.data?.items).toHaveLength(2);
  expect(fetch.mock.calls.map(([query]) => query.offset)).toEqual([0, 2]);
});

/** A deletion can remove a whole appended page; invalidation then recomputes continuation. */
it("drops stale appended pages when a refreshed first page now contains the entire list", async () => {
  let rows = [task(0), task(1), task(2)];
  const fetch = vi.spyOn(datasetApi, "fetchOwnTaskPage").mockImplementation(async (query) => ({
    items: rows.slice(query.offset, query.offset + query.limit),
    offset: query.offset, limit: query.limit, total: rows.length,
  }));
  const { client, Wrapper } = wrapper();
  const { result } = renderHook(() => useInfiniteOwnTaskRows("creator", 2, { provenance: "contributed" }), { wrapper: Wrapper });
  await waitFor(() => expect(result.current.hasNextPage).toBe(true));
  await act(async () => { await result.current.fetchNextPage({ cancelRefetch: false }); });
  await waitFor(() => expect(result.current.data?.items).toHaveLength(3));
  rows = [task(0)];
  await act(async () => { await client.invalidateQueries({ queryKey: ["tasks", "creator"] }); });

  await waitFor(() => expect(result.current.data?.items.map((row) => row.id)).toEqual(["task-0"]));
  expect(result.current.data?.total).toBe(1);
  expect(result.current.hasNextPage).toBe(false);
  expect(fetch.mock.calls.map(([query]) => query.offset)).toEqual([0, 2, 0]);
});
