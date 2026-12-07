import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { BenchmarkSession } from "@/lib/benchmark-session";
import * as identityStore from "@/lib/identity-store";
import type { ZeroCustomBenchmark } from "@/lib/zero-reads";
import * as customBenchmarksApi from "./custom-benchmarks-client";
import { customBenchmarkKeys, useCustomBenchmark } from "./custom-benchmarks-hooks";
import { customBenchmark, zeroCustomBenchmark } from "./custom-benchmarks.test-support";

const zeroBenchmarkMock = vi.hoisted(
  /** Allocate mutable Zero custom benchmark stub state for override tests. */
  () => ({
    value: undefined as ZeroCustomBenchmark | { zeroReadRevokedAt: number } | undefined,
  }),
);

vi.mock(
  "@/lib/zero-reads",
  /** Override `useZeroCustomBenchmark` while keeping real Zero read helpers intact. */
  async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
    return {
      ...actual,
      /** Return the stubbed Zero benchmark header state for override tests. */
      useZeroCustomBenchmark: () => zeroBenchmarkMock.value,
    };
  },
);

afterEach(
  /** Reset Zero header stub and restored globals between override tests. */
  () => {
    zeroBenchmarkMock.value = undefined;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  },
);

it("clears Zero row immediately when an on-demand post-Zero REST recheck fails with 403/404", /** Verify post-Zero 403 REST failure masks replicated Zero row. */ async () => {
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(err403);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Revoked Share",
  });
  /** Provide query cache wrapper for post-Zero refusal test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(/** Render hook for post-Zero refusal test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Revoked Share");

  await act(/** Trigger post-Zero REST recheck. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err403);
});

it("stops applying post-Zero REST permission overrides once newer Zero permissions arrive", /** Verify newer Zero permissions override stale post-Zero REST permission downgrades. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Shared Benchmark",
  });
  const restDowngraded = customBenchmark({ benchmarkId, ownerId: "other-owner", canEdit: false, canLaunch: false });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(restDowngraded);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for restored Edit permissions test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: true }] };
  const hook = renderHook(/** Render hook for permission restoration test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.canEdit).toBe(true);

  // Downgrade recheck via REST overrides stale Zero Edit right away.
  await act(/** Trigger post-Zero REST permission recheck. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.canEdit).toBe(false);
  expect(hook.result.current.data?.canLaunch).toBe(false);

  // Zero catches up to View, then later owner restores Edit.
  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: false }] };
  hook.rerender();
  expect(hook.result.current.data?.canEdit).toBe(false);

  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: true }] };
  hook.rerender();
  expect(hook.result.current.data?.canEdit).toBe(true);
});

it("merges updated REST display fields while Zero lags and resets when identity role or Zero row changes", /** Assert post-Zero REST display merge and snapshot invalidation on role/row updates. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "viewer-1",
    name: "Old Name",
    description: "Old Desc",
  });
  const restFresh = customBenchmark({
    benchmarkId,
    ownerId: "viewer-1",
    name: "Updated REST Name",
    description: "Updated Desc",
    taskCount: 4,
    canEdit: false,
    canLaunch: true,
  });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(restFresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for post-Zero display field merge test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  identityStore.setIdentity(identityStore.PRESETS.admin);
  zeroBenchmarkMock.value = { ...baseRow };
  const hook = renderHook(/** Render hook for post-Zero REST display merge test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Old Name");

  // On-demand REST recheck surfaces fresh name, description, taskCount, and permissions immediately.
  await act(/** Trigger post-Zero REST recheck. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.name).toBe("Updated REST Name");
  expect(hook.result.current.data?.taskCount).toBe(4);
  expect(hook.result.current.data?.canEdit).toBe(false);

  // Role change drops the stale REST override and re-derives capabilities from Zero.
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  hook.rerender();
  expect(hook.result.current.data?.canEdit).toBe(true);
  expect(hook.result.current.data?.name).toBe("Old Name");
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

it("masks Zero row when a pre-Zero in-flight REST request settles with 403 after Zero appears", /** Verify in-flight pre-Zero 403 masks stale Zero row until newer Zero permissions arrive. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  let rejectInFlight!: (error: Error) => void;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockImplementation(
    /** Return deferred promise so 403 settles after Zero mounts. */
    () =>
      new Promise(/** Capture rejector for pre-Zero REST request. */ (_resolve, reject) => {
        rejectInFlight = reject;
      }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for pre-Zero 403 race test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(/** Render hook while REST request starts before Zero row appears. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });

  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Zero Row",
  });
  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: false }] };
  hook.rerender();
  expect(hook.result.current.data?.name).toBe("Zero Row");

  await act(/** Settle pre-Zero request with 403 after Zero snapshot became active. */ async () => {
    rejectInFlight(err403);
    await Promise.resolve();
  });
  await waitFor(/** Confirm Zero row is masked and 403 error surfaces. */ () => expect(hook.result.current.data).toBeUndefined());
  expect(hook.result.current.error).toBe(err403);

  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: true }] };
  hook.rerender();
  expect(hook.result.current.data?.canEdit).toBe(true);
});

it("masks Zero header immediately when the cache provider marks the detail query refused", /** Verify external QueryCache refusal errors mask stale Zero rows until newer Zero state arrives. */ () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for cache-provider refusal test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Zero Secret",
  });
  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: true }] };
  const hook = renderHook(/** Render hook while Zero row is active. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Zero Secret");

  // Simulate BenchmarkCacheProvider marking the matching detail query as refused on a child 404.
  const err404 = Object.assign(new Error("No benchmark"), { status: 404, purged: true });
  client.getQueryCache().find({ queryKey: customBenchmarkKeys.detail("viewer-1", benchmarkId), exact: true })?.setState({
    data: undefined,
    dataUpdatedAt: 0,
    status: "error",
    error: err404,
  });
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err404);

  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: false }] };
  hook.rerender();
  expect(hook.result.current.data?.name).toBe("Zero Secret");
  expect(hook.result.current.data?.canEdit).toBe(false);
});

it("keeps the Zero header through another benchmark's 403, then hides it on its own", /** Verify the session-wide purge is not read as this benchmark's refusal. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const forbidden = Object.assign(new Error("Forbidden"), { status: 403 });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(forbidden);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Purge benchmark reads the way the signed-in app does. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}><BenchmarkSession>{children}</BenchmarkSession></QueryClientProvider>;
  }

  zeroBenchmarkMock.value = zeroCustomBenchmark({ ownerId: "other-owner", name: "Still Shared" });
  const hook = renderHook(/** Render the benchmark Zero serves. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  const detail = client.getQueryCache().find({ queryKey: customBenchmarkKeys.detail("viewer-1", benchmarkId), exact: true });

  await act(/** Refuse a different benchmark. */ async () => {
    await client.fetchQuery({ queryKey: customBenchmarkKeys.detail("viewer-1", "another"), queryFn: /** Answer 403. */ () => Promise.reject(forbidden) }).catch(/** Expected. */ () => {});
  });
  await waitFor(/** The purge reached this benchmark's read. */ () => expect(detail?.state.error).toMatchObject({ status: 401, purged: true }));
  hook.rerender();
  expect(hook.result.current.data?.name).toBe("Still Shared");
  expect(hook.result.current.error).toBeNull();

  await act(/** Refuse this benchmark itself. */ async () => {
    await hook.result.current.refetch();
  });
  await waitFor(/** Its own refusal hides it. */ () => expect(hook.result.current.data).toBeUndefined());
  expect(hook.result.current.error).toBe(forbidden);
});

it("keeps an active Zero row visible on mount even when QueryCache holds an older 404 error", /** Verify pre-existing QueryCache refusal on mount precedes initial Zero snapshot. */ () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const err404 = Object.assign(new Error("Previously missing"), { status: 404 });
  const detailKey = customBenchmarkKeys.detail("viewer-1", benchmarkId);
  client.setQueryData(detailKey, customBenchmark({ benchmarkId, name: "Prior Cached" }));
  const cacheEntry = client.getQueryCache().find({ queryKey: detailKey, exact: true });
  expect(cacheEntry).toBeDefined();
  cacheEntry!.setState({
    data: undefined,
    dataUpdatedAt: 0,
    status: "error",
    error: err404,
    errorUpdatedAt: Date.now() - 5_000,
  });
  expect(cacheEntry!.state.error).toBe(err404);
  /** Provide query cache wrapper with pre-existing error state. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = zeroCustomBenchmark({
    ownerId: "viewer-1",
    name: "Newly Shared Zero",
    approvedTaskCount: 2,
  });
  const hook = renderHook(/** Render hook with active Zero row and stale QueryCache error. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Newly Shared Zero");
  expect(hook.result.current.error).toBeNull();
});

it("surfaces transient 503 refetch errors over an active Zero row until retry succeeds", /** Verify post-Zero transient errors stay inspectable for retry while keeping Zero header visible. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const err503 = Object.assign(new Error("Service unavailable"), { status: 503 });
  const fresh = customBenchmark({ benchmarkId, name: "Recovered Name" });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockRejectedValueOnce(err503)
    .mockRejectedValueOnce(err503)
    .mockResolvedValueOnce(fresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for post-Zero transient error test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = zeroCustomBenchmark();
  const hook = renderHook(/** Render hook with active Zero row for transient error retry test. */ () => useCustomBenchmark("dev-contributor", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Zero Name");
  expect(hook.result.current.error).toBeNull();

  await act(/** Trigger failing post-Zero REST recheck. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.name).toBe("Zero Name");
  expect(hook.result.current.isError).toBe(true);
  expect(hook.result.current.error).toBe(err503);

  zeroBenchmarkMock.value = {
    ...(zeroBenchmarkMock.value as ZeroCustomBenchmark),
    name: "Zero Renamed",
    updatedAt: 2500,
  };
  hook.rerender();
  await waitFor(/** Confirm transient error clears when Zero display snapshot advances. */ () => expect(hook.result.current.isError).toBe(false));
  expect(hook.result.current.data?.name).toBe("Zero Renamed");
  expect(hook.result.current.error).toBeNull();

  await act(/** Trigger second failing post-Zero REST recheck to test manual retry recovery. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.error).toBe(err503);

  await act(/** Retry post-Zero REST recheck and verify error clears. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.name).toBe("Recovered Name");
  expect(hook.result.current.isError).toBe(false);
  expect(hook.result.current.error).toBeNull();
  expect(read).toHaveBeenCalledTimes(3);
});

it("keeps a post-Zero 403 refusal hidden across subsequent Zero display-field updates", /** Verify display updates cannot clear a post-Zero 403 access refusal. */ async () => {
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(err403);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  /** Provide query cache wrapper for post-Zero display-update refusal test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Initial Private",
    description: "Secret notes",
    viewerShare: [{ userId: "viewer-1", canEdit: false }],
  });
  zeroBenchmarkMock.value = baseRow;
  const hook = renderHook(/** Render hook with active Zero row for refusal persistence test. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Initial Private");

  await act(/** Trigger post-Zero REST recheck returning 403. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err403);

  zeroBenchmarkMock.value = {
    ...baseRow,
    name: "Renamed Private",
    description: "Edited secret notes",
    approvedTaskCount: 5,
    hasPrompts: true,
    updatedAt: 3000,
  };
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err403);
});

it("preserves REST capability downgrades across delayed Zero display-only updates until access catches up or REST confirms restoration", /** Verify display-only Zero updates surface fresh display fields without dropping a REST capability downgrade. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const restDowngraded = customBenchmark({
    benchmarkId,
    ownerId: "other-owner",
    name: "REST Old Name",
    canEdit: false,
    canShare: false,
    canLaunch: false,
    canPublish: false,
    locked: true,
  });
  const restRestored = customBenchmark({
    benchmarkId,
    ownerId: "other-owner",
    name: "Zero Renamed",
    canEdit: true,
    canShare: false,
    canLaunch: true,
    canPublish: false,
    locked: false,
  });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockResolvedValueOnce(restDowngraded)
    .mockResolvedValueOnce(restRestored);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for REST capability downgrade persistence test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Initial Zero Name",
    description: "Initial desc",
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  });
  zeroBenchmarkMock.value = baseRow;
  const hook = renderHook(/** Render hook with Edit share while REST downgrades to View. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.canEdit).toBe(true);
  expect(hook.result.current.data?.canLaunch).toBe(true);

  await act(/** Trigger post-Zero REST recheck returning View-only capabilities. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.canEdit).toBe(false);
  expect(hook.result.current.data?.canLaunch).toBe(false);
  expect(hook.result.current.data?.locked).toBe(true);

  // Delayed Zero display-only update arrives before the share grant change:
  // display fields update from Zero, while capability downgrades stay enforced.
  zeroBenchmarkMock.value = {
    ...baseRow,
    name: "Zero Renamed",
    approvedTaskCount: 4,
    updatedAt: 3000,
  };
  hook.rerender();
  expect(hook.result.current.data?.name).toBe("Zero Renamed");
  expect(hook.result.current.data?.taskCount).toBe(4);
  expect(hook.result.current.data?.canEdit).toBe(false);
  expect(hook.result.current.data?.canLaunch).toBe(false);
  expect(hook.result.current.data?.locked).toBe(true);

  // A subsequent authorization check confirming restoration restores Edit/Launch.
  await act(/** Trigger follow-up REST recheck confirming Edit restoration. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.canEdit).toBe(true);
  expect(hook.result.current.data?.canLaunch).toBe(true);
  expect(hook.result.current.data?.locked).toBe(false);
  expect(read).toHaveBeenCalledTimes(2);
});

it("keeps a post-Zero 403 refusal masked across unmount and remount until Zero access changes", /** Verify remounting while Zero still holds a revoked row preserves the post-Zero refusal until access updates. */ async () => {
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(err403);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  /** Provide persistent query cache wrapper across unmount and remount. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Revoked Private",
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  });
  zeroBenchmarkMock.value = baseRow;
  const firstMount = renderHook(/** Mount hook before post-Zero revocation refusal. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(firstMount.result.current.data?.name).toBe("Revoked Private");

  await act(/** Trigger post-Zero REST recheck returning 403. */ async () => {
    await firstMount.result.current.refetch();
  });
  expect(firstMount.result.current.data).toBeUndefined();
  expect(firstMount.result.current.error).toBe(err403);

  // Navigate away and return while Zero still holds the old grant row.
  firstMount.unmount();
  const remount = renderHook(/** Remount hook with the same stale Zero access state. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(remount.result.current.data).toBeUndefined();
  expect(remount.result.current.error).toBe(err403);

  // Once Zero replicates a newer authorization state, the header updates cleanly.
  zeroBenchmarkMock.value = { ...baseRow, viewerShare: [{ userId: "viewer-1", canEdit: false }] };
  remount.rerender();
  expect(remount.result.current.data?.name).toBe("Revoked Private");
  expect(remount.result.current.data?.canEdit).toBe(false);
});

it("preserves REST capability downgrades across unmount and remount until Zero access updates or REST confirms restoration", /** Verify remounting while Zero still holds a stale edit share keeps the REST downgrade active across display updates and remounts. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const restDowngraded = customBenchmark({
    benchmarkId,
    ownerId: "other-owner",
    name: "REST Old Name",
    canEdit: false,
    canShare: false,
    canLaunch: false,
    canPublish: false,
    locked: true,
  });
  const restRestored = customBenchmark({
    benchmarkId,
    ownerId: "other-owner",
    name: "Restored Name",
    canEdit: true,
    canShare: false,
    canLaunch: true,
    canPublish: false,
    locked: false,
  });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockResolvedValueOnce(restDowngraded)
    .mockResolvedValueOnce({ ...restDowngraded })
    .mockResolvedValueOnce(restRestored);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // Seed an existing cached REST payload sharing arrays with `restDowngraded` so structuralSharing synthesizes `query.data`.
  client.setQueryData(
    customBenchmarkKeys.detail("viewer-1", benchmarkId),
    customBenchmark({ benchmarkId, ownerId: "other-owner", name: "REST Old Name", canEdit: true }),
  );
  /** Provide persistent query cache wrapper across unmount and remount. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Initial Zero Name",
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  });
  zeroBenchmarkMock.value = baseRow;
  const firstMount = renderHook(/** Mount hook before post-Zero downgrade check. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(firstMount.result.current.data?.canEdit).toBe(true);

  await act(/** Trigger post-Zero REST recheck downgrading to View. */ async () => {
    await firstMount.result.current.refetch();
  });
  await act(/** Trigger second deep-equal post-Zero REST recheck exercising structural sharing reuse. */ async () => {
    await firstMount.result.current.refetch();
  });
  expect(firstMount.result.current.data?.canEdit).toBe(false);
  expect(firstMount.result.current.data?.canLaunch).toBe(false);

  // Navigate away and back while Zero still holds the old grant row (including a delayed display update).
  firstMount.unmount();
  zeroBenchmarkMock.value = { ...baseRow, name: "Delayed Zero Display", updatedAt: 3000 };
  const remount = renderHook(/** Remount hook with the same stale Zero access state. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(remount.result.current.data?.name).toBe("Delayed Zero Display");
  expect(remount.result.current.data?.canEdit).toBe(false);
  expect(remount.result.current.data?.canLaunch).toBe(false);
  expect(remount.result.current.data?.locked).toBe(true);

  // A follow-up REST confirmation on remount restores Edit/Launch cleanly.
  await act(/** Confirm capability restoration over REST after remount. */ async () => {
    await remount.result.current.refetch();
  });
  expect(remount.result.current.data?.canEdit).toBe(true);
  expect(remount.result.current.data?.canLaunch).toBe(true);
  expect(remount.result.current.data?.locked).toBe(false);
});

it("preserves REST capability downgrades across a failed 503 retry, Zero display update, and remount", /** Verify transient 503 failure + display update cannot clear a prior capability downgrade before remount. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const restDowngraded = customBenchmark({
    benchmarkId,
    ownerId: "other-owner",
    name: "REST View Only",
    canEdit: false,
    canLaunch: false,
  });
  const err503 = Object.assign(new Error("Service unavailable"), { status: 503 });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockResolvedValueOnce(restDowngraded)
    .mockRejectedValueOnce(err503);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide persistent query cache wrapper across downgrade, failed retry, display update, and remount. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Initial Zero Name",
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  });
  zeroBenchmarkMock.value = baseRow;
  const firstMount = renderHook(/** Mount hook before downgrade and failed retry. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });

  await act(/** Confirm View-only downgrade over REST. */ async () => {
    await firstMount.result.current.refetch();
  });
  expect(firstMount.result.current.data?.canEdit).toBe(false);

  // Subsequent REST check fails transiently with 503, then Zero pushes a display update.
  await act(/** Trigger transient 503 failure after downgrade. */ async () => {
    await firstMount.result.current.refetch();
  });
  expect(firstMount.result.current.error).toBe(err503);

  zeroBenchmarkMock.value = { ...baseRow, name: "Zero Renamed After 503", updatedAt: 3000 };
  firstMount.rerender();
  expect(firstMount.result.current.data?.name).toBe("Zero Renamed After 503");
  expect(firstMount.result.current.data?.canEdit).toBe(false);
  expect(firstMount.result.current.data?.canLaunch).toBe(false);

  // Remount still keeps the confirmed downgrade instead of restoring stale Zero actions.
  firstMount.unmount();
  const remount = renderHook(/** Remount hook after transient error cleared on display update. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(remount.result.current.data?.name).toBe("Zero Renamed After 503");
  expect(remount.result.current.data?.canEdit).toBe(false);
  expect(remount.result.current.data?.canLaunch).toBe(false);
});

it("keeps a post-Zero 403 refusal latched across a pending retry and a 503 failure until access confirms", /** Verify clicking Retry on a post-Zero 403 does not re-expose the Zero row during fetch or on 503. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  const err503 = Object.assign(new Error("Service unavailable"), { status: 503 });
  const restored = customBenchmark({ benchmarkId, ownerId: "other-owner", name: "Restored Access", canEdit: false });
  let resolveRetry!: (value: typeof restored) => void;
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockRejectedValueOnce(err403)
    .mockRejectedValueOnce(err503)
    .mockImplementationOnce(
      /** Defer final retry resolution so pending state can be asserted. */
      () => new Promise<typeof restored>(/** Capture resolver for pending retry. */ (resolve) => {
        resolveRetry = resolve;
      }),
    );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for post-Zero refusal retry test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Secret Zero Header",
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  });
  const hook = renderHook(/** Render hook with active Zero row before 403 refusal. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(hook.result.current.data?.name).toBe("Secret Zero Header");

  await act(/** Trigger initial post-Zero 403 refusal. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err403);

  // Retry fails transiently with 503 -> stale Zero header must stay hidden.
  await act(/** Trigger retry returning 503 after 403 refusal. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err503);

  // Subsequent pending retry (even after cache error reset) keeps stale Zero header hidden until 200 settles.
  let pendingRetry!: Promise<unknown>;
  await act(/** Start third retry and simulate reset pending state while in flight. */ async () => {
    pendingRetry = hook.result.current.refetch();
    client.getQueryCache().find({ queryKey: customBenchmarkKeys.detail("viewer-1", benchmarkId), exact: true })?.setState({
      error: null,
      status: "pending",
    });
  });
  expect(hook.result.current.data).toBeUndefined();

  await act(/** Resolve third retry cleanly with HTTP 200 confirmation. */ async () => {
    resolveRetry(restored);
    await pendingRetry;
  });
  expect(hook.result.current.data?.name).toBe("Restored Access");
  expect(hook.result.current.error).toBeNull();
  expect(read).toHaveBeenCalledTimes(3);
});

it("keeps a post-Zero 403 refusal latched across a prior 200, 503 retry, and Zero display update until a new 200 confirms", /** Verify a Zero display update after 200 -> 403 -> 503 cannot un-latch the refusal by restoring stale cached 200 data. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const priorOk = customBenchmark({ benchmarkId, ownerId: "other-owner", name: "Prior 200", canEdit: false });
  const freshOk = customBenchmark({ benchmarkId, ownerId: "other-owner", name: "Fresh 200 Confirmed", canEdit: false });
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  const err503 = Object.assign(new Error("Service unavailable"), { status: 503 });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockResolvedValueOnce(priorOk)
    .mockRejectedValueOnce(err403)
    .mockRejectedValueOnce(err503)
    .mockResolvedValueOnce(freshOk);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for 200 -> 403 -> 503 -> display-update refusal test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const baseRow = zeroCustomBenchmark({
    ownerId: "other-owner",
    name: "Initial Private",
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  });
  zeroBenchmarkMock.value = baseRow;
  const hook = renderHook(/** Render hook with active Zero row before 200 -> 403 -> 503 sequence. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });

  await act(/** Populate cache via initial post-Zero REST 200 downgrade. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.name).toBe("Prior 200");

  await act(/** Subsequent post-Zero REST check fails with 403 while stale 200 data remains cached. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error).toBe(err403);

  await act(/** Retry fails transiently with 503 while stale 200 data remains cached. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data).toBeUndefined();

  // Delayed Zero display update must clear only the 503 error state without restoring stale 200 or un-latching 403.
  await act(/** Flush Zero display update and cache state synchronization. */ () => {
    zeroBenchmarkMock.value = { ...baseRow, name: "Delayed Display Update", updatedAt: 3000 };
    hook.rerender();
  });
  expect(hook.result.current.data).toBeUndefined();
  await waitFor(/** Confirm Zero display update restored latched 403 error after clearing transient 503. */ () => expect(hook.result.current.error).toBe(err403));
  expect(hook.result.current.data).toBeUndefined();

  // Only a genuinely new HTTP 200 settled after the refusal un-latches the refusal.
  await act(/** Resolve follow-up REST 200 confirming restored access. */ async () => {
    await hook.result.current.refetch();
  });
  expect(hook.result.current.data?.name).toBe("Fresh 200 Confirmed");
  expect(hook.result.current.error).toBeNull();
});

it("evicts remembered post-Zero overrides when QueryCache removes the detail query", /** Verify evicting the QueryCache detail entry clears remembered post-Zero refusal and detail overrides. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const detailKey = customBenchmarkKeys.detail("viewer-1", benchmarkId);
  const err403 = Object.assign(new Error("Forbidden"), { status: 403 });
  const downgraded = customBenchmark({ benchmarkId, ownerId: "other-owner", canEdit: false, canLaunch: false });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockResolvedValueOnce(downgraded)
    .mockRejectedValueOnce(err403);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for override eviction test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = {
    ...zeroCustomBenchmark({ ownerId: "other-owner", name: "Shared" }),
    viewerShare: [{ userId: "viewer-1", canEdit: true }],
  };
  const firstMount = renderHook(/** Render initial hook to record downgrade and refusal overrides. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  await act(/** Record a post-Zero capability downgrade first. */ async () => {
    await firstMount.result.current.refetch();
  });
  expect(firstMount.result.current.data?.canEdit).toBe(false);

  await act(/** Record a post-Zero 403 refusal override next. */ async () => {
    await firstMount.result.current.refetch();
  });
  expect(firstMount.result.current.data).toBeUndefined();
  firstMount.unmount();

  // Removing the detail query from QueryCache (as GC does after unmount) evicts remembered overrides.
  client.removeQueries({ queryKey: detailKey, exact: true });

  const afterEviction = renderHook(/** Remount after QueryCache removal and confirm Zero header is active again. */ () => useCustomBenchmark("viewer-1", benchmarkId, 0), { wrapper: Wrapper });
  expect(afterEviction.result.current.data?.name).toBe("Shared");
  expect(afterEviction.result.current.data?.canEdit).toBe(true);
});
