import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./custom-benchmarks-client";
import { customBenchmark, zeroCustomBenchmark } from "./custom-benchmarks.test-support";
import { useCommunityBenchmarks } from "./custom-benchmarks-hooks";

const replica = vi.hoisted(() => ({ rows: undefined as unknown }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/zero-reads")>(),
  useZeroCommunityBenchmarks: () => replica.rows,
}));
vi.mock("./person-names-hooks", () => ({ usePersonNames: () => ({ data: new Map(), isSuccess: true }) }));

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
  replica.rows = [zeroCustomBenchmark({ name: "İstanbul", visibility: "public", publishedAt: 10, domainKeys: ["finance"] })];
  const fetch = vi.spyOn(api, "fetchCommunityBenchmarks").mockResolvedValue([customBenchmark({ name: "İstanbul" })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Search and select a domain. */ ({ domain }) => useCommunityBenchmarks("dev-contributor", { q: "i", domain }),
    { wrapper: Wrapper, initialProps: { domain: "finance" } });
  await waitFor(/** Wait for matching search ids. */ () => expect(hook.result.current.data?.[0]?.name).toBe("İstanbul"));
  hook.rerender({ domain: "science" });
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith({ q: "i" }, expect.anything());
  fetch.mockRestore();
});
