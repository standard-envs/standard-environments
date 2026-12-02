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

it("searches the replica while facets remain local", /** Text and domain filter the same live rows. */ () => {
  replica.rows = [zeroCustomBenchmark({ name: "İstanbul", visibility: "public", publishedAt: 10, domainKeys: ["finance"] }),
    zeroCustomBenchmark({ benchmarkId: "22222222-2222-4222-8222-222222222222", name: "Replica only", visibility: "public", publishedAt: 9, domainKeys: ["finance"] })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search and select a domain. */ ({ domain }) => useCommunityBenchmarks("dev-contributor", { q: "stan", domain }),
    { wrapper: Wrapper, initialProps: { domain: "finance" } });
  expect(hook.result.current.data?.[0]?.name).toBe("İstanbul");
  expect(hook.result.current.data?.map(/** Select result names. */ row => row.name)).toEqual(["İstanbul"]);
  hook.rerender({ domain: "science" });
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).not.toHaveBeenCalled();
  fetch.mockRestore();
});


it("exposes a failed fallback search refresh instead of cached results", /** A stale REST search must not hide its refresh error. */ async () => {
  replica.rows = undefined;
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

it("updates a live search after a rename despite an older REST cache", /** Replica rows replace old matching search ids. */ () => {
  replica.rows = [zeroCustomBenchmark({ name: "Old name", visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(customBenchmarkKeys.community("dev-contributor", { q: "Old" }), [customBenchmark({ name: "Old name" })]);
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search the live list. */ () => useCommunityBenchmarks("dev-contributor", { q: "Old" }), { wrapper: Wrapper });
  expect(hook.result.current.data?.[0]?.name).toBe("Old name");
  replica.rows = [zeroCustomBenchmark({ name: "New name", visibility: "public", publishedAt: 10 })];
  hook.rerender();
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).not.toHaveBeenCalled();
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

it("does not show unrelated replica rows for a local search", /** Nonmatching rows never wait on a REST search. */ () => {
  replica.rows = [zeroCustomBenchmark({ name: "Other", visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search while the replica has an unrelated row. */ () => useCommunityBenchmarks("dev-contributor", { q: "Visible" }), { wrapper: Wrapper });
  expect(hook.result.current.isPending).toBe(false);
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).not.toHaveBeenCalled();
  fetch.mockRestore();
});

it("searches names and descriptions literally without a REST read", /** Search keeps replica order and applies both facets. */ () => {
  replica.rows = [
    zeroCustomBenchmark({ benchmarkId: "11111111-1111-4111-8111-111111111111", name: "A%_\\B", description: "other", visibility: "public", publishedAt: 30, domainKeys: ["finance"], capabilityKeys: ["analysis"] }),
    zeroCustomBenchmark({ benchmarkId: "22222222-2222-4222-8222-222222222222", name: "Other", description: "a%_\\b in description", visibility: "public", publishedAt: 20, domainKeys: ["finance"], capabilityKeys: ["analysis"] }),
    zeroCustomBenchmark({ benchmarkId: "33333333-3333-4333-8333-333333333333", name: "AxxyB", visibility: "public", publishedAt: 10, domainKeys: ["finance"], capabilityKeys: ["analysis"] }),
    zeroCustomBenchmark({ benchmarkId: "44444444-4444-4444-8444-444444444444", name: "a%_\\b", visibility: "public", publishedAt: 5, domainKeys: ["science"], capabilityKeys: ["analysis"] }),
  ];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search the finance rows. */ () => useCommunityBenchmarks("dev-contributor", { q: "  a%_\\b  ", domain: "finance", capability: "analysis" }), { wrapper: Wrapper });
  expect(hook.result.current.data?.map(/** Select ids in display order. */ row => row.benchmarkId)).toEqual(["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]);
  expect(fetch).not.toHaveBeenCalled();
  replica.rows = [];
  hook.rerender();
  expect(hook.result.current.data).toEqual([]);
  fetch.mockRestore();
});

it("preserves the search length limit without a REST read", /** The API counts Unicode characters, not UTF-16 code units. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "𐐀".repeat(200), visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search with the requested text. */ ({ q }) => useCommunityBenchmarks("dev-contributor", { q }), { wrapper: Wrapper, initialProps: { q: "𐐀".repeat(200) } });
  expect(hook.result.current.data?.length).toBe(1);
  hook.rerender({ q: "𐐀".repeat(201) });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toMatchObject({ status: 422, message: "String should have at most 200 characters" });
  const error = hook.result.current.error;
  expect(error).toBeInstanceOf(api.CustomBenchmarkRequestError);
  hook.rerender({ q: "𐐀".repeat(201) });
  expect(hook.result.current.error).toBe(error);
  const secondHook = renderHook(({ q }) => useCommunityBenchmarks("dev-contributor", { q }), { wrapper: Wrapper, initialProps: { q: "𐐀".repeat(201) } });
  expect(secondHook.result.current.error).toBeInstanceOf(api.CustomBenchmarkRequestError);
  expect(secondHook.result.current.error).not.toBe(error);
  await hook.result.current.refetch();
  expect(fetch).not.toHaveBeenCalled();
  fetch.mockRestore();
});

it("keeps the REST path's two stages of whitespace trimming", /** Python strips NEL after the browser's initial trim. */ () => {
  replica.rows = [zeroCustomBenchmark({ name: "Alpha", visibility: "public", publishedAt: 10 })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Include Python-only whitespace. */ () => useCommunityBenchmarks("dev-contributor", { q: "\u0085alpha\u0085" }), { wrapper: Wrapper });
  expect(hook.result.current.data?.[0]?.name).toBe("Alpha");
  expect(fetch).not.toHaveBeenCalled();
  fetch.mockRestore();
});

it("searches without String.toWellFormed on older browsers", /** URL encoding still replaces unpaired surrogates. */ () => {
  replica.rows = [zeroCustomBenchmark({ name: "X\uFFFDY", visibility: "public", publishedAt: 10 })];
  const method = Object.getOwnPropertyDescriptor(String.prototype, "toWellFormed");
  Object.defineProperty(String.prototype, "toWellFormed", { value: undefined, configurable: true });
  try {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    /** Provide an isolated query client. */
    function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
    const hook = renderHook(/** Search with an unpaired surrogate. */ () => useCommunityBenchmarks("dev-contributor", { q: "x\uD800y" }), { wrapper: Wrapper });
    expect(hook.result.current.data?.[0]?.name).toBe("X\uFFFDY");
  } finally {
    if (method) Object.defineProperty(String.prototype, "toWellFormed", method);
  }
});


it("passes search and facets to REST when Zero disconnects", /** A disconnected search keeps the fallback contract. */ async () => {
  replica.rows = [zeroCustomBenchmark({ name: "Alpha", visibility: "public", publishedAt: 10, domainKeys: ["finance"], capabilityKeys: ["analysis"] })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockResolvedValue([customBenchmark({ name: "Alpha" })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const filters = { q: "Alpha", domain: "finance", capability: "analysis" };
  const hook = renderHook(/** Open the filtered list. */ () => useCommunityBenchmarks("dev-contributor", filters), { wrapper: Wrapper });
  expect(hook.result.current.data?.[0]?.name).toBe("Alpha");
  expect(fetch).not.toHaveBeenCalled();
  replica.rows = undefined;
  hook.rerender();
  await waitFor(/** Wait for the fallback query. */ () => expect(fetch).toHaveBeenCalledWith(filters, expect.anything()));
  await waitFor(/** Render the fallback answer. */ () => expect(hook.result.current.data?.[0]?.name).toBe("Alpha"));
  fetch.mockRestore();
});
