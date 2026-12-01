import { hashKey, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { BenchmarkCacheProvider } from "@/lib/benchmark-cache/provider";
import type { CacheEntry } from "@/lib/benchmark-cache/protocol";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomBenchmark } from "@/lib/zero-reads";
import * as customBenchmarksApi from "./custom-benchmarks-client";
import { customBenchmarkKeys, useCustomBenchmark } from "./custom-benchmarks-hooks";
import { customBenchmark, zeroCustomBenchmark } from "./custom-benchmarks.test-support";

const zeroBenchmarkMock = vi.hoisted(
  /** Allocate mutable Zero custom benchmark and cache-restore stub state for hook tests. */
  () => ({
    value: undefined as typeof ZERO_PENDING | ZeroCustomBenchmark | { zeroReadRevokedAt: number } | undefined,
    restore: undefined as ((key: string) => Promise<CacheEntry | undefined>) | undefined,
  }),
);

vi.mock(
  "@/lib/benchmark-cache/client",
  /** Keep BenchmarkCacheProvider ready with an in-memory cache port when a test wraps with it. */
  () => ({
    setBenchmarkCache: /** Leave cache ownership with the test wrapper. */ () => {},
    /** In-memory stub for browser persistence in hooks tests. */
    BenchmarkCache: class {
      epoch = 1;
      /** Bind the cache stub to the active identity scope. */
      constructor(readonly scope: string) {}
      /** Open the cache stub cleanly without identity mismatch. */
      async open() { return false; }
      /** Return deferred or immediate cached entries for delayed-restore tests. */
      async get(key: string) { return zeroBenchmarkMock.restore?.(key); }
      /** Ignore cache persistence writes in hooks tests. */
      async put() {}
      /** Advance epoch on invalidation. */
      async clear() { this.epoch += 1; }
      /** Advance epoch on cross-tab purge synchronization. */
      async synchronize() { this.epoch += 1; }
      /** Release the cache stub. */
      close() {}
    },
  }),
);

vi.mock(
  "@/lib/zero-reads",
  /** Override `useZeroCustomBenchmark` while keeping real Zero read helpers intact. */
  async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
    return {
      ...actual,
      /** Return the stubbed Zero benchmark header state for hooks tests. */
      useZeroCustomBenchmark: () => zeroBenchmarkMock.value,
    };
  },
);

afterEach(
  /** Reset Zero header stub and restored globals between fallback tests. */
  () => {
    zeroBenchmarkMock.value = undefined;
    zeroBenchmarkMock.restore = undefined;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  },
);

it("withholds stale cached REST data and refetches immediately on Zero revocation", /** Verify revocation hides stale cached REST data and triggers immediate refetch. */ async () => {
  const stale = customBenchmark({ name: "Stale Cached" });
  const fresh = customBenchmark({ name: "Fresh Primary" });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(fresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const now = Date.now();
  client.setQueryData(customBenchmarkKeys.detail("viewer-1", benchmarkId), stale, { updatedAt: now - 5_000 });
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    ownerId: "viewer-1",
    name: "Replicated",
  });
  /** Provide query cache wrapper for revocation refetch test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(/** Render hook for revocation refetch test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Replicated");
  expect(read).not.toHaveBeenCalled();

  zeroBenchmarkMock.value = { zeroReadRevokedAt: now - 500 };
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(true);

  await waitFor(/** Confirm post-revocation REST refetch runs once. */ () => expect(read).toHaveBeenCalledTimes(1));
  await waitFor(/** Confirm fresh REST payload replaces revoked row. */ () => expect(hook.result.current.data?.name).toBe("Fresh Primary"));
});

it("keeps pre-revocation cached data hidden when the post-revocation REST refetch fails", /** Assert stale REST payload remains undefined if revocation refetch errors. */ async () => {
  const stale = customBenchmark({ name: "Stale Private", canEdit: true });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(new Error("503 Service Unavailable"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const now = Date.now();
  client.setQueryData(customBenchmarkKeys.detail("viewer-1", benchmarkId), stale, { updatedAt: now - 5_000 });
  zeroBenchmarkMock.value = { zeroReadRevokedAt: now - 500 };
  /** Provide query cache wrapper for revocation error test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(/** Render hook with cached pre-revocation data. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data).toBeUndefined();
  await waitFor(/** Wait for failing post-revocation REST fetch. */ () => expect(read).toHaveBeenCalledTimes(1));
  await waitFor(/** Wait for query error state. */ () => expect(hook.result.current.isError).toBe(true));
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(false);
});

it("keeps an in-flight pre-revocation REST response masked even if it settles after revokedAt", /** Defer both pre- and post-revocation requests to confirm late stale payload stays hidden until fresh resolves. */ async () => {
  const stale = customBenchmark({ name: "Stale In-Flight" });
  const fresh = customBenchmark({ name: "Post-Revocation Fresh" });
  let resolveSlow!: (value: typeof stale) => void;
  let resolveFresh!: (value: typeof fresh) => void;
  const slowPromise = new Promise<typeof stale>(/** Capture deferred resolver for pre-revocation request. */ (resolve) => {
    resolveSlow = resolve;
  });
  const freshPromise = new Promise<typeof fresh>(/** Capture deferred resolver for post-revocation request. */ (resolve) => {
    resolveFresh = resolve;
  });
  let callCount = 0;
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockImplementation(
    /** Return deferred pre-revocation then post-revocation REST responses. */
    () => {
      callCount += 1;
      return callCount === 1 ? slowPromise : freshPromise;
    },
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  /** Provide query cache wrapper for in-flight revocation race test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  // Start request 1 while Zero is absent (startedAt < revokedAt).
  const hook = renderHook(/** Render hook for Zero-absent revocation race test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  await waitFor(/** Wait for request 1 start. */ () => expect(read).toHaveBeenCalledTimes(1));

  // Revocation happens after request 1 started, then request 1 resolves AFTER revokedAt.
  await act(/** Advance clock past request 1 start before recording revocation. */ async () => {
    await new Promise(/** Wait 15ms for distinct timestamps. */ (resolve) => setTimeout(resolve, 15));
  });
  zeroBenchmarkMock.value = { zeroReadRevokedAt: Date.now() };
  hook.rerender();

  await act(/** Settle request 1 after revocation while request 2 remains pending. */ async () => {
    resolveSlow(stale);
    await Promise.resolve();
  });
  await waitFor(/** Confirm post-revocation request has started. */ () => expect(read).toHaveBeenCalledTimes(2));
  // Pre-revocation payload must remain hidden while post-revocation refetch is still pending.
  expect(hook.result.current.data).toBeUndefined();

  await act(/** Settle post-revocation request. */ async () => {
    resolveFresh(fresh);
    await Promise.resolve();
  });
  await waitFor(/** Verify fresh payload is surfaced once request 2 finishes. */ () => expect(hook.result.current.data?.name).toBe("Post-Revocation Fresh"));
});

it("keeps an in-flight pre-revocation response masked when the post-revocation refetch fails", /** Confirm late in-flight stale data never surfaces when revocation refetch rejects. */ async () => {
  const stale = customBenchmark({ name: "Stale In-Flight" });
  let resolveSlow!: (value: typeof stale) => void;
  const slowPromise = new Promise<typeof stale>(/** Capture resolver for pre-revocation REST call. */ (resolve) => {
    resolveSlow = resolve;
  });
  let callCount = 0;
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockImplementation(
    /** Return slow initial promise then failing post-revocation refetch. */
    () => {
      callCount += 1;
      return callCount === 1 ? slowPromise : Promise.reject(new Error("503 Service Unavailable"));
    },
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  /** Provide query cache wrapper for in-flight revocation error test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(/** Render hook for in-flight failure masking test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  await waitFor(/** Wait for initial REST call. */ () => expect(read).toHaveBeenCalledTimes(1));

  // Request 1 started at t0; wait past t0, let Request 1 settle at t1 so dataUpdatedAt > revokedAt,
  // then record revocation at t0 < revokedAt < t1 before Request 2 rejects.
  await act(/** Advance clock past request 1 start. */ async () => {
    await new Promise(/** Wait 15ms for distinct timestamps. */ (resolve) => setTimeout(resolve, 15));
  });
  const revokedAt = Date.now();
  await act(/** Resolve request 1 after revocation timestamp. */ async () => {
    await new Promise(/** Wait 10ms after revokedAt. */ (resolve) => setTimeout(resolve, 10));
    resolveSlow(stale);
    await Promise.resolve();
  });
  await waitFor(/** Confirm request 1 settled before revocation state applies. */ () => expect(hook.result.current.data?.name).toBe("Stale In-Flight"));

  zeroBenchmarkMock.value = { zeroReadRevokedAt: revokedAt };
  hook.rerender();

  await waitFor(/** Wait for second REST refetch attempt. */ () => expect(read).toHaveBeenCalledTimes(2));
  await waitFor(/** Wait for post-revocation error state. */ () => expect(hook.result.current.isError).toBe(true));
  expect(hook.result.current.data).toBeUndefined();
});

it("refetches on mount when already revoked and fresh cached REST data predates revocation", /** Verify fresh cached pre-revocation data triggers refetch on revoked mount. */ async () => {
  const stale = customBenchmark({ name: "Stale Cached" });
  const fresh = customBenchmark({ name: "Fresh Revoked Mount" });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(fresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const now = Date.now();
  client.setQueryData(customBenchmarkKeys.detail("viewer-1", benchmarkId), stale, { updatedAt: now - 5_000 });
  zeroBenchmarkMock.value = { zeroReadRevokedAt: now - 500 };
  /** Provide query cache wrapper for revoked mount with fresh cache test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(/** Render hook for revoked-mount fresh-cache refetch test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  await waitFor(/** Confirm refetch fires on mount even when staleTime is Infinity. */ () => expect(read).toHaveBeenCalledTimes(1));
  await waitFor(/** Confirm fresh post-revocation payload is displayed. */ () => expect(hook.result.current.data?.name).toBe("Fresh Revoked Mount"));
});

it("suppresses REST fetches while Zero is ZERO_PENDING until Zero settles", /** Verify REST fallback stays disabled during ZERO_PENDING and runs once Zero falls back. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const restDetail = customBenchmark({ benchmarkId, name: "REST After Pending" });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(restDetail);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for ZERO_PENDING suppression test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = ZERO_PENDING;
  const hook = renderHook(/** Render hook while Zero replica is pending. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(true);
  await act(
    /** Allow effects and timers to settle while Zero remains pending. */
    async () => {
      await new Promise(/** Wait 15ms while ZERO_PENDING holds. */ (resolve) => setTimeout(resolve, 15));
    },
  );
  expect(read).not.toHaveBeenCalled();

  // Falling back to REST once Zero reports absent runs the detail fetch cleanly.
  zeroBenchmarkMock.value = undefined;
  hook.rerender();
  await waitFor(/** Wait for fallback REST read to complete. */ () => expect(hook.result.current.data?.name).toBe("REST After Pending"));
  expect(read).toHaveBeenCalledTimes(1);
});

it("refetches on revocation with cached REST data even while readEpoch is Infinity", /** Verify revocation refetches cached pre-revocation data regardless of non-finite readEpoch. */ async () => {
  const stale = customBenchmark({ name: "Stale Cached" });
  const fresh = customBenchmark({ name: "Revoked Infinite Epoch" });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(fresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const now = Date.now();
  client.setQueryData(customBenchmarkKeys.detail("viewer-1", benchmarkId), stale, { updatedAt: now - 5_000 });
  zeroBenchmarkMock.value = { zeroReadRevokedAt: now - 500 };
  /** Provide query cache wrapper for non-finite epoch revocation test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(/** Render hook with readEpoch Infinity while already revoked. */ () => useCustomBenchmark("viewer-1", benchmarkId, Infinity), { wrapper: Wrapper });
  await waitFor(/** Wait for revocation refetch even with Infinity epoch. */ () => expect(read).toHaveBeenCalledTimes(1));
  await waitFor(/** Confirm fresh REST response renders after refetch. */ () => expect(hook.result.current.data?.name).toBe("Revoked Infinite Epoch"));
});

it("forces a REST check and hides fresh cache when Zero settles with no row", /** Verify transitioning from ZERO_PENDING to undefined masks fresh cache until REST confirms. */ async () => {
  const stale = customBenchmark({ name: "Fresh Cached Private" });
  const fresh = customBenchmark({ name: "Fresh Confirmed Public" });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(fresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  client.setQueryData(customBenchmarkKeys.detail("viewer-1", benchmarkId), stale, { updatedAt: Date.now() });
  /** Provide query cache wrapper for empty Zero settlement test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = ZERO_PENDING;
  const hook = renderHook(/** Render hook while Zero is pending over fresh REST cache. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  zeroBenchmarkMock.value = undefined;
  hook.rerender();

  await waitFor(/** Confirm REST authorization read runs despite fresh cache. */ () => expect(read).toHaveBeenCalledTimes(1));
  await waitFor(/** Confirm fresh REST response supersedes stale cache. */ () => expect(hook.result.current.data?.name).toBe("Fresh Confirmed Public"));
});

it("cancels and refetches when Zero settles empty while a pre-pending REST fetch is still in flight", /** Verify pre-pending in-flight REST read is canceled and refetched after empty Zero settlement. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const stale = customBenchmark({ benchmarkId, name: "Stale Pre-Pending" });
  const fresh = customBenchmark({ benchmarkId, name: "Fresh Post-Empty" });
  let resolveSlow!: (value: typeof stale) => void;
  let calls = 0;
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockImplementation(
    /** Return deferred pre-pending promise on call 1 and fresh payload on call 2. */
    () => {
      calls += 1;
      if (calls === 1) {
        return new Promise<typeof stale>(/** Capture resolver for pre-pending fetch. */ (resolve) => {
          resolveSlow = resolve;
        });
      }
      return Promise.resolve(fresh);
    },
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for pre-pending in-flight empty settlement test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(/** Render hook starting with pre-pending REST fetch. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  await waitFor(/** Wait for initial REST fetch to begin. */ () => expect(read).toHaveBeenCalledTimes(1));

  // Zero turns pending then settles empty while call 1 is still in flight.
  zeroBenchmarkMock.value = ZERO_PENDING;
  hook.rerender();
  zeroBenchmarkMock.value = undefined;
  hook.rerender();

  await waitFor(/** Confirm forced post-settlement refetch runs and surfaces fresh data. */ () => expect(hook.result.current.data?.name).toBe("Fresh Post-Empty"));
  expect(read).toHaveBeenCalledTimes(2);
  resolveSlow(stale);
});

it("hides cached REST detail while Zero is ZERO_PENDING", /** Verify stale REST cache stays hidden while Zero replica read is still pending. */ () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(
    customBenchmarkKeys.detail("viewer-1", benchmarkId),
    customBenchmark({ benchmarkId, name: "Stale Cached Secret" }),
    { updatedAt: Date.now() },
  );
  /** Provide query cache wrapper with fresh cached REST header. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = ZERO_PENDING;
  const hook = renderHook(/** Render hook while Zero replica is pending over cached REST payload. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isPending).toBe(true);
});

it("refetches when a fresh cached row is restored after Zero already settled empty", /** Verify async BenchmarkCacheProvider restore after empty Zero settlement stays masked and forces REST check. */ async () => {
  const viewer = identityStore.getSnapshot();
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("navigator", { ...navigator, locks: {} });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const detailKey = customBenchmarkKeys.detail(viewer.userId, benchmarkId);
  const stale = customBenchmark({ benchmarkId, name: "Delayed Restored Stale" });
  const fresh = customBenchmark({ benchmarkId, name: "Confirmed After Restore" });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let resolveFresh!: (value: typeof fresh) => void;
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockImplementation(
    /** Defer forced post-restore REST check so stale masking can be observed before fresh resolves. */
    () =>
      new Promise<typeof fresh>(/** Capture resolver for post-restore REST check. */ (resolve) => {
        resolveFresh = resolve;
      }),
  );
  let resolveRestore: ((entry: CacheEntry | undefined) => void) | undefined;
  zeroBenchmarkMock.restore = /** Defer IndexedDB restore until after Zero settles empty. */ () =>
    new Promise<CacheEntry | undefined>(/** Capture resolver for async cache entry lookup. */ (resolve) => {
      resolveRestore = resolve;
    });
  /** Wrap test hook in IdentityProvider and BenchmarkCacheProvider so useBenchmarkQuery gates initial fetch on cache restore. */
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <IdentityProvider initialIdentity={viewer}>
          <BenchmarkCacheProvider>{children}</BenchmarkCacheProvider>
        </IdentityProvider>
      </QueryClientProvider>
    );
  }

  zeroBenchmarkMock.value = ZERO_PENDING;
  const hook = renderHook(/** Render hook starting pending while cache restore is still in flight. */ () => useCustomBenchmark(viewer.userId, benchmarkId, 0), { wrapper: Wrapper });
  await waitFor(/** Wait for async cache lookup to start under BenchmarkCacheProvider. */ () => expect(resolveRestore).toBeDefined());
  expect(read).not.toHaveBeenCalled();

  // Zero answers empty before async cache restore settles; REST stays idle while cache restore blocks useQuery.
  zeroBenchmarkMock.value = undefined;
  hook.rerender();
  expect(read).not.toHaveBeenCalled();

  // Cache restore finishes later with a <30s fresh stale entry and re-enables useQuery.
  await act(/** Complete async cache restore with fresh-timestamped stale entry. */ async () => {
    resolveRestore!({
      key: hashKey(detailKey),
      value: stale,
      updatedAt: Date.now() - 5_000,
      epoch: 1,
    });
    await Promise.resolve();
  });

  // Stale restored entry stays masked while forced REST check runs cleanly to replace it.
  await waitFor(/** Confirm forced REST recheck runs once despite <30s cache entry. */ () => expect(read).toHaveBeenCalledTimes(1));
  expect(hook.result.current.data).toBeUndefined();

  await act(/** Settle fresh post-restore REST confirmation. */ async () => {
    resolveFresh(fresh);
    await Promise.resolve();
  });
  await waitFor(/** Wait for confirmed REST payload after delayed restore. */ () => expect(hook.result.current.data?.name).toBe("Confirmed After Restore"));
});
