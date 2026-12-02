import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./custom-benchmarks-client";
import { customBenchmark, zeroCustomBenchmark } from "./custom-benchmarks.test-support";
import { customBenchmarkKeys, useCommunityBenchmarks } from "./custom-benchmarks-hooks";

const replica = vi.hoisted(/** Keep the replica and name data stable between renders. */ () => ({ rows: undefined as unknown, names: new Map() }));
vi.mock("@/lib/zero-reads", /** Replace only the Community read. */ async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/zero-reads")>(),
  useZeroCommunityBenchmarks: /** Supply the replica answer. */ () => replica.rows,
}));
vi.mock("./person-names-hooks", /** Supply a stable names map. */ () => ({ usePersonNames: /** Return the names answer. */ () => ({ data: replica.names, isSuccess: true }) }));

it("filters a shared replicated community list without a REST read", /** Verify facets and live removal. */ () => {
  replica.rows = [
    zeroCustomBenchmark({ name: "Visible", visibility: "public", publishedAt: 10, domainKeys: ["finance"] }),
    zeroCustomBenchmark({ benchmarkId: "22222222-2222-4222-8222-222222222222", name: "Other", visibility: "public", publishedAt: 9, domainKeys: ["science"] }),
  ];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Read the selected domain. */ ({ domain }) => useCommunityBenchmarks("dev-contributor", { domain }), { wrapper: Wrapper, initialProps: { domain: "finance" } });
  expect(hook.result.current.data?.map(/** Select the display name. */ row => row.name)).toEqual(["Visible"]);
  hook.rerender({ domain: "science" });
  expect(hook.result.current.data?.map(/** Select the display name. */ row => row.name)).toEqual(["Other"]);
  replica.rows = [];
  hook.rerender({ domain: "science" });
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).not.toHaveBeenCalled();
  fetch.mockRestore();
});

it("waits for a pending replica without using cached REST results", /** A pending answer is neither empty nor unavailable. */ () => {
  replica.rows = ZERO_PENDING;
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Read while the replica starts. */ () => useCommunityBenchmarks("dev-contributor"), { wrapper: Wrapper });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isPending).toBe(true);
  expect(fetch).not.toHaveBeenCalled();
  fetch.mockRestore();
});

it("uses PostgreSQL search results while facets remain local", /** Search ids are intersected with current replica rows. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "İstanbul", visibility: "public", publishedAt: 10, domainKeys: ["finance"] }),
    zeroCustomBenchmark({ benchmarkId: "22222222-2222-4222-8222-222222222222", name: "Replica only", visibility: "public", publishedAt: 9, domainKeys: ["finance"] })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockResolvedValue([customBenchmark({ name: "İstanbul" }),
    customBenchmark({ benchmarkId: "33333333-3333-4333-8333-333333333333", name: "REST only" })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search and select a domain. */ ({ domain }) => useCommunityBenchmarks("dev-contributor", { q: "i", domain }),
    { wrapper: Wrapper, initialProps: { domain: "finance" } });
  await waitFor(/** Wait for matching search ids. */ () => expect(hook.result.current.data?.[0]?.name).toBe("İstanbul"));
  expect(hook.result.current.data?.map(/** Select result names. */ row => row.name)).toEqual(["İstanbul"]);
  hook.rerender({ domain: "science" });
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith({ q: "i" }, expect.anything());
  fetch.mockRestore();
});


it("exposes a failed search refresh instead of cached results", /** A stale search answer must not hide its refresh error. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "Visible", visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockResolvedValueOnce([customBenchmark({ name: "Visible" })]).mockRejectedValue(new Error("search failed"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Open a search. */ () => useCommunityBenchmarks("dev-contributor", { q: "Visible" }), { wrapper: Wrapper });
  await waitFor(/** Wait for its first answer. */ () => expect(hook.result.current.data?.[0]?.name).toBe("Visible"));
  await hook.result.current.refetch();
  await waitFor(/** Report the failed refresh. */ () => expect(hook.result.current.error?.message).toBe("search failed"));
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isError).toBe(true);
  fetch.mockRestore();
});


it("refreshes a cached REST list when the replica disconnects", /** An earlier fallback answer must be re-read on a new disconnect. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "Published", visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockResolvedValue([]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(customBenchmarkKeys.community("dev-contributor"), [customBenchmark({ name: "Old" })]);
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Open the live list. */ () => useCommunityBenchmarks("dev-contributor"), { wrapper: Wrapper });
  expect(hook.result.current.data?.[0]?.name).toBe("Published");
  replica.rows = undefined;
  hook.rerender();
  await waitFor(/** Wait for the new fallback answer. */ () => expect(hook.result.current.data).toEqual([]));
  expect(fetch).toHaveBeenCalledTimes(1);
  fetch.mockRestore();
});

it("does not show stale search matches after a failed refresh", /** A renamed row must not remain under its old search. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "Old name", visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockResolvedValueOnce([customBenchmark({ name: "Old name" })]).mockRejectedValue(new Error("search failed"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search for the old name. */ () => useCommunityBenchmarks("dev-contributor", { q: "Old" }), { wrapper: Wrapper });
  await waitFor(/** Wait for the first match. */ () => expect(hook.result.current.data?.[0]?.name).toBe("Old name"));
  replica.rows = [zeroCustomBenchmark({ name: "New name", visibility: "public", publishedAt: 10 })];
  hook.rerender();
  await hook.result.current.refetch();
  await waitFor(/** A failed refresh must expose the error rather than an outdated match. */ () => expect(hook.result.current.error?.message).toBe("search failed"));
  expect(hook.result.current.data).toBeUndefined();
  fetch.mockResolvedValueOnce([]);
  await hook.result.current.refetch();
  await waitFor(/** A successful retry returns the current matches. */ () => expect(hook.result.current.data).toEqual([]));
  fetch.mockRestore();
});

it("clears an old REST error while the replica starts", /** A reconnect should show loading, not a stale fallback failure. */ async () => {
  replica.rows = undefined;
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockRejectedValue(new Error("offline"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Read the list through its fallback. */ () => useCommunityBenchmarks("dev-contributor"), { wrapper: Wrapper });
  await waitFor(/** Wait for the fallback failure. */ () => expect(hook.result.current.error?.message).toBe("offline"));
  replica.rows = ZERO_PENDING;
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBeNull();
  expect(hook.result.current.isError).toBe(false);
  expect(hook.result.current.status).toBe("pending");
  fetch.mockRestore();
});

it("waits for search matches before showing replicated rows", /** A search with no answer must not show the unfiltered list. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "Other", visibility: "public", publishedAt: 10 })];
  let answer!: (rows: ReturnType<typeof customBenchmark>[]) => void;
  const pending = new Promise<ReturnType<typeof customBenchmark>[]>(/** Hold the search until the assertions run. */ resolve => { answer = resolve; });
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockReturnValue(pending);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search while the replica has an unrelated row. */ () => useCommunityBenchmarks("dev-contributor", { q: "Visible" }), { wrapper: Wrapper });
  expect(hook.result.current.isPending).toBe(true);
  expect(hook.result.current.data).toBeUndefined();
  answer([]);
  await waitFor(/** An empty answer shows no matches. */ () => expect(hook.result.current.data).toEqual([]));
  fetch.mockRestore();
});
