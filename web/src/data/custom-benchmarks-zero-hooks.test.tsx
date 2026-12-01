import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCustomBenchmark } from "@/lib/zero-reads";
import * as customBenchmarksApi from "./custom-benchmarks-client";
import { customBenchmark, zeroCustomBenchmark } from "./custom-benchmarks.test-support";
import * as personNamesApi from "./person-names-client";
import { useBehindForksSummary, useCustomBenchmark } from "./custom-benchmarks-hooks";

const zeroBenchmarkMock = vi.hoisted(
  /** Allocate mutable Zero custom benchmark stub state for header mapping tests. */
  () => ({
    value: undefined as typeof ZERO_PENDING | ZeroCustomBenchmark | { zeroReadRevokedAt: number } | undefined,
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
  /** Clear stubbed Zero header state and restore spies between tests. */
  () => {
    zeroBenchmarkMock.value = undefined;
    vi.restoreAllMocks();
  },
);

it("serves replicated header fields via Zero with 0 REST reads even when freshAfter advances", /** Assert replicated header reads make 0 REST calls across freshAfter advances. */ async () => {
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    name: "Replicated benchmark",
    description: "Header from Zero",
    tags: ["zero"],
    approvedTaskCount: 7,
    hasPrompts: true,
  });
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark");
  const names = vi.spyOn(personNamesApi, "fetchPersonNames");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for replicated header test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(
    /** Render `useCustomBenchmark` for replicated header test. */
    ({ at }) => useCustomBenchmark("dev-contributor", "5d0c1e2f-0000-4000-8000-00000000c0de", at),
    { wrapper: Wrapper, initialProps: { at: 5 } },
  );
  expect(hook.result.current.fromZero).toBe(true);
  expect(hook.result.current.data?.name).toBe("Replicated benchmark");
  expect(hook.result.current.data?.taskCount).toBe(7);
  expect(hook.result.current.data?.hasPrompts).toBe(true);
  expect(hook.result.current.data?.canEdit).toBe(true);
  expect(read).not.toHaveBeenCalled();
  expect(names).not.toHaveBeenCalled();

  hook.rerender({ at: 6 });
  await act(
    /** Flush microtasks after `freshAfter` advances. */
    async () => {
      await new Promise(/** Yield one macrotask tick. */ (resolve) => setTimeout(resolve, 0));
    },
  );
  expect(read).not.toHaveBeenCalled();
});

it("computes viewer-scoped taskCount from approvedTaskCount and matching unapprovedCounts", /** Verify taskCount totals for recipient, author, and admin viewers. */ () => {
  const baseRow: ZeroCustomBenchmark = zeroCustomBenchmark({
    ownerId: "owner-1",
    name: "Shared with hidden draft",
    approvedTaskCount: 2,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for viewer count scoping test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  // Recipient receives no unapproved count rows and sees only approved members.
  zeroBenchmarkMock.value = { ...baseRow, unapprovedCounts: [] };
  const recipient = renderHook(/** Render hook for recipient viewer. */ () => useCustomBenchmark("viewer-2", baseRow.benchmarkId, 0), { wrapper: Wrapper });
  expect(recipient.result.current.data?.taskCount).toBe(2);

  // Author receives their personal unapproved count row.
  zeroBenchmarkMock.value = { ...baseRow, unapprovedCounts: [{ key: "user:owner-1", taskCount: 1 }] };
  const owner = renderHook(/** Render hook for benchmark owner. */ () => useCustomBenchmark("owner-1", baseRow.benchmarkId, 0), { wrapper: Wrapper });
  expect(owner.result.current.data?.taskCount).toBe(3);

  // Admin uses audience:evidence exclusively rather than double-counting personal keys.
  identityStore.setIdentity(identityStore.PRESETS.admin);
  zeroBenchmarkMock.value = {
    ...baseRow,
    unapprovedCounts: [{ key: "audience:evidence", taskCount: 2 }, { key: "user:owner-1", taskCount: 1 }],
  };
  const admin = renderHook(/** Render hook for admin viewer. */ () => useCustomBenchmark("owner-1", baseRow.benchmarkId, 0), { wrapper: Wrapper });
  expect(admin.result.current.data?.taskCount).toBe(4);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

it("resolves ownerName through usePersonNames for replicated public benchmarks only", /** Verify public replicated rows resolve ownerName through usePersonNames without detail fetch. */ async () => {
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    ownerId: "owner-42",
    name: "Public benchmark",
    visibility: "public",
    publishedAt: 1500,
    approvedTaskCount: 3,
  });
  const names = vi
    .spyOn(personNamesApi, "fetchPersonNames")
    .mockResolvedValue(new Map([["owner-42", { name: "Ada Lovelace", role: "contributor" }]]));
  const read = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for public owner name test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  const hook = renderHook(
    /** Render `useCustomBenchmark` for replicated public owner name test. */
    () => useCustomBenchmark("viewer-1", "5d0c1e2f-0000-4000-8000-00000000c0de", 1),
    { wrapper: Wrapper },
  );
  await waitFor(/** Wait for owner display name lookup to settle. */ () => expect(hook.result.current.data?.ownerName).toBe("Ada Lovelace"));
  expect(names).toHaveBeenCalledWith(["owner-42"], expect.anything());
  expect(read).not.toHaveBeenCalled();
  expect(hook.result.current.data?.locked).toBe(true);

  read.mockResolvedValueOnce(customBenchmark({ benchmarkId: "5d0c1e2f-0000-4000-8000-00000000c0de", visibility: "public", ownerId: "owner-42", ownerName: "Ada Old" }));
  await act(
    /** Trigger post-Zero REST recheck carrying an older ownerName snapshot. */
    async () => { await hook.result.current.refetch(); },
  );
  expect(hook.result.current.data?.ownerName).toBe("Ada Lovelace");

  names.mockResolvedValueOnce(new Map([["owner-42", { name: "Grace Hopper", role: "contributor" }]]));
  await act(
    /** Invalidate owner name query so live rename replaces overlay ownerName. */
    async () => { await client.invalidateQueries({ queryKey: ["person-names"] }); },
  );
  await waitFor(/** Wait for updated live owner name to take precedence. */ () => expect(hook.result.current.data?.ownerName).toBe("Grace Hopper"));
});

it("serves useBehindForksSummary from Zero for the owner and falls back to REST only when absent or mismatched", /** Verify Zero-first behind-forks summary skips REST for owner rows, suppresses while pending, and falls back when absent or mismatched. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const fetchSummary = vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(true);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide query cache wrapper for behind-forks summary hook test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  // While Zero is pending, REST fallback stays suppressed.
  zeroBenchmarkMock.value = ZERO_PENDING;
  const hook = renderHook(
    /** Render `useBehindForksSummary` for owner. */
    () => useBehindForksSummary("owner-1", benchmarkId, true),
    { wrapper: Wrapper },
  );
  expect(hook.result.current.isPending).toBe(true);
  expect(fetchSummary).not.toHaveBeenCalled();

  // Owner's replicated behindForks row answers true without REST.
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: { ownerId: "owner-1", hasUpdates: true },
  });
  hook.rerender();
  expect(hook.result.current.data).toBe(true);
  expect(hook.result.current.isPending).toBe(false);
  expect(fetchSummary).not.toHaveBeenCalled();

  // Live update to false propagates without REST.
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: { ownerId: "owner-1", hasUpdates: false },
  });
  hook.rerender();
  expect(hook.result.current.data).toBe(false);
  expect(fetchSummary).not.toHaveBeenCalled();

  // Missing behindForks row falls back to REST.
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: null,
  });
  hook.rerender();
  await waitFor(/** Wait for REST fallback when Zero row lacks behindForks. */ () => expect(hook.result.current.data).toBe(true));
  expect(fetchSummary).toHaveBeenCalledTimes(1);
});

it("hides stale cached REST summary and forces a fresh fetch when Zero disconnects or revokes within staleTime", /** Verify Zero exit/revocation hides pre-Zero cached REST state and bypasses staleTime. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  let resolveFresh!: (value: boolean) => void;
  const freshPromise = new Promise<boolean>(/** Capture resolver for the post-Zero fresh REST read. */ (resolve) => {
    resolveFresh = resolve;
  });
  const fetchSummary = vi
    .spyOn(customBenchmarksApi, "fetchBehindForksSummary")
    .mockResolvedValueOnce(true)
    .mockReturnValueOnce(freshPromise);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
  });
  /** Provide query cache wrapper with 30s staleTime matching production. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  // Step 1: REST caches true while Zero is absent.
  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(
    /** Render `useBehindForksSummary` across REST -> Zero -> revoked fallback. */
    () => useBehindForksSummary("owner-1", benchmarkId, true),
    { wrapper: Wrapper },
  );
  await waitFor(/** Wait for initial REST cache fill. */ () => expect(hook.result.current.data).toBe(true));
  expect(fetchSummary).toHaveBeenCalledTimes(1);

  // Step 2: Zero delivers false.
  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: { ownerId: "owner-1", hasUpdates: false },
  });
  hook.rerender();
  expect(hook.result.current.data).toBe(false);

  // Step 3: Zero is revoked within 30s staleTime; cached true must stay hidden and a fresh fetch must run.
  zeroBenchmarkMock.value = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isPending).toBe(true);
  await waitFor(/** Wait for fresh post-revocation REST fetch bypassing staleTime. */ () => expect(fetchSummary).toHaveBeenCalledTimes(2));
  expect(hook.result.current.data).toBeUndefined();

  await act(/** Resolve the fresh REST read to false. */ async () => {
    resolveFresh(false);
    await freshPromise;
  });
  await waitFor(/** Wait for fresh REST answer to replace pending state. */ () => expect(hook.result.current.data).toBe(false));
  expect(hook.result.current.isPending).toBe(false);
});

it("keeps pre-Zero cached REST summary hidden when a post-revocation refresh fails", /** Verify a failed post-revocation fetch surfaces the error without restoring pre-Zero cached data. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const fetchSummary = vi
    .spyOn(customBenchmarksApi, "fetchBehindForksSummary")
    .mockResolvedValueOnce(true)
    .mockRejectedValueOnce(new Error("summary failed"));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
  });
  /** Provide query cache wrapper with 30s staleTime for failed fallback test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(
    /** Render `useBehindForksSummary` across REST -> Zero -> failed revoked fallback. */
    () => useBehindForksSummary("owner-1", benchmarkId, true),
    { wrapper: Wrapper },
  );
  await waitFor(/** Wait for initial REST cache fill. */ () => expect(hook.result.current.data).toBe(true));

  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: { ownerId: "owner-1", hasUpdates: false },
  });
  hook.rerender();
  expect(hook.result.current.data).toBe(false);

  zeroBenchmarkMock.value = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  await waitFor(/** Wait for failed post-revocation REST refresh to surface error. */ () => expect(hook.result.current.isError).toBe(true));
  expect(fetchSummary).toHaveBeenCalledTimes(2);
  expect(hook.result.current.data).toBeUndefined();
});

it("hides pre-pending cached REST summary and forces a fresh fetch when ZERO_PENDING settles absent within staleTime", /** Verify ZERO_PENDING settling absent bypasses staleTime instead of restoring pre-pending cached REST state. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  let resolveFresh!: (value: boolean) => void;
  const freshPromise = new Promise<boolean>(/** Capture resolver for post-pending fresh REST read. */ (resolve) => {
    resolveFresh = resolve;
  });
  const fetchSummary = vi
    .spyOn(customBenchmarksApi, "fetchBehindForksSummary")
    .mockResolvedValueOnce(true)
    .mockReturnValueOnce(freshPromise);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
  });
  /** Provide query cache wrapper with 30s staleTime for pending-settlement test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(
    /** Render `useBehindForksSummary` across REST -> ZERO_PENDING -> absent settlement. */
    () => useBehindForksSummary("owner-1", benchmarkId, true),
    { wrapper: Wrapper },
  );
  await waitFor(/** Wait for initial REST cache fill. */ () => expect(hook.result.current.data).toBe(true));

  zeroBenchmarkMock.value = ZERO_PENDING;
  hook.rerender();
  expect(hook.result.current.isPending).toBe(true);

  zeroBenchmarkMock.value = undefined;
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isPending).toBe(true);
  await waitFor(/** Wait for fresh REST read bypassing staleTime after empty settlement. */ () => expect(fetchSummary).toHaveBeenCalledTimes(2));

  await act(/** Resolve the fresh REST read to false. */ async () => {
    resolveFresh(false);
    await freshPromise;
  });
  await waitFor(/** Wait for fresh REST result to render. */ () => expect(hook.result.current.data).toBe(false));
});

it("does not trigger fallback REST refetch if the hook unmounts while cancelQueries is pending", /** Verify unmount during pending fallback cancelQueries skips the post-cancellation REST refetch. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const fetchSummary = vi
    .spyOn(customBenchmarksApi, "fetchBehindForksSummary")
    .mockResolvedValueOnce(true)
    .mockResolvedValueOnce(false);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
  });
  /** Provide query cache wrapper with 30s staleTime for unmount cancellation test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(
    /** Render `useBehindForksSummary` before unmounting during fallback cancellation. */
    () => useBehindForksSummary("owner-1", benchmarkId, true),
    { wrapper: Wrapper },
  );
  await waitFor(/** Wait for initial REST cache fill. */ () => expect(hook.result.current.data).toBe(true));

  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: { ownerId: "owner-1", hasUpdates: false },
  });
  hook.rerender();
  expect(hook.result.current.data).toBe(false);

  let resolveCancel!: () => void;
  const cancelPromise = new Promise<void>(/** Hold cancelQueries pending until after unmount. */ (resolve) => {
    resolveCancel = resolve;
  });
  const cancelSpy = vi.spyOn(client, "cancelQueries").mockReturnValueOnce(cancelPromise);

  zeroBenchmarkMock.value = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  await waitFor(/** Wait for fallback effect to start cancelQueries. */ () => expect(cancelSpy).toHaveBeenCalledTimes(1));

  hook.unmount();
  await act(/** Settle cancelQueries after unmount and flush microtasks. */ async () => {
    resolveCancel();
    await cancelPromise;
    await new Promise(/** Yield one macrotask tick. */ (resolve) => setTimeout(resolve, 0));
  });

  expect(fetchSummary).toHaveBeenCalledTimes(1);
});

it("unblocks all mounted useBehindForksSummary observers sharing a deduplicated post-Zero fetch", /** Verify two mounted observers leaving Zero together both receive the shared REST settlement. */ async () => {
  const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
  const fetchSummary = vi
    .spyOn(customBenchmarksApi, "fetchBehindForksSummary")
    .mockResolvedValueOnce(true)
    .mockResolvedValueOnce(false);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
  });
  /** Provide shared query cache wrapper for multi-observer fallback test. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  zeroBenchmarkMock.value = undefined;
  const hook = renderHook(
    /** Render two `useBehindForksSummary` observers for the same benchmark. */
    () => ({
      first: useBehindForksSummary("owner-1", benchmarkId, true),
      second: useBehindForksSummary("owner-1", benchmarkId, true),
    }),
    { wrapper: Wrapper },
  );
  await waitFor(/** Wait for initial shared REST fill on both observers. */ () => {
    expect(hook.result.current.first.data).toBe(true);
    expect(hook.result.current.second.data).toBe(true);
  });

  zeroBenchmarkMock.value = zeroCustomBenchmark({
    benchmarkId,
    ownerId: "owner-1",
    behindForks: { ownerId: "owner-1", hasUpdates: false },
  });
  hook.rerender();
  expect(hook.result.current.first.data).toBe(false);
  expect(hook.result.current.second.data).toBe(false);

  zeroBenchmarkMock.value = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  await waitFor(/** Wait for both observers to settle from the deduplicated fresh REST fetch. */ () => {
    expect(hook.result.current.first.data).toBe(false);
    expect(hook.result.current.first.isPending).toBe(false);
    expect(hook.result.current.second.data).toBe(false);
    expect(hook.result.current.second.isPending).toBe(false);
  });
  expect(fetchSummary).toHaveBeenCalledTimes(2);
});
