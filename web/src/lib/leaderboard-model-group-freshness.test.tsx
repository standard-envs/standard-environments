import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { type ReactNode } from "react";
import { useModelGroupFreshness } from "./leaderboard-model-group-freshness";

const state = vi.hoisted(/** Share a mutable replica fixture with the mocked module. */ () => ({ replica: undefined as unknown }));
vi.mock("@/lib/zero-reads", /** Replace Zero reads with an observable replica fixture. */ () => ({ useZeroReadClient: /** Expose the current replica fixture. */ () => state.replica, zeroReadQueries: { modelGroupSettings: { get: /** Retain the metadata query arguments. */ (args: unknown) => args } } }));
const OWNER = ["custom-benchmarks", "owner", "leaderboard", "benchmark", "model-groups", "custom"];

/** Mount a single owner subscription with observable invalidations. */
function mount(client = new QueryClient(), id = "settings-id", key = OWNER) {
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const hook = renderHook(/** Subscribe the hook to the current settings owner. */ ({ id, key }) => useModelGroupFreshness(id, key), { initialProps: { id, key }, wrapper: /** Provide the same query owner as the mounted page. */ ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
  return { ...hook, client, invalidate };
}

afterEach(/** Restore subscriptions and real timers between cases. */ () => { cleanup(); vi.useRealTimers(); state.replica = undefined; });

it("invalidates one owner on dirty, updated and computed metadata and releases the subscription", /** Invalidate only the subscribed owner for metadata changes and removal. */ () => {
  let listener!: (row: unknown) => void;
  const unsubscribe = vi.fn(); const destroy = vi.fn();
  const materialize = vi.fn(/** Materialize an observable settings subscription. */ () => ({ addListener: /** Capture the metadata listener and supply its cleanup. */ (callback: typeof listener) => { listener = callback; return unsubscribe; }, destroy }));
  state.replica = { materialize, connection: { state: { current: { name: "connected" }, subscribe: /** Supply connection subscription cleanup. */ () => vi.fn() } } };
  const { invalidate, unmount } = mount();
  expect(materialize).toHaveBeenCalledWith({ settingsId: "settings-id" }, { ttl: 60 });
  const clean = { id: "settings-id", dirty: false, updatedAt: 1, computedAt: 1 };
  act(/** Deliver settings metadata to its subscription. */ () => listener(clean)); act(/** Deliver settings metadata to its subscription. */ () => listener(clean));
  expect(invalidate).toHaveBeenCalledTimes(1);
  act(/** Deliver settings metadata to its subscription. */ () => listener({ ...clean, dirty: true, updatedAt: 2 }));
  act(/** Deliver settings metadata to its subscription. */ () => listener({ ...clean, updatedAt: 2, computedAt: 3 }));
  act(/** Deliver removed settings metadata. */ () => listener(undefined));
  expect(invalidate).toHaveBeenCalledTimes(4);
  expect(invalidate).toHaveBeenLastCalledWith({ queryKey: OWNER });
  unmount(); expect(unsubscribe).toHaveBeenCalledOnce(); expect(destroy).toHaveBeenCalledOnce();
});

it("uses one batched fallback timer for the owner and stops it on unmount", /** Reconcile one owner until its last subscription closes. */ () => {
  vi.useFakeTimers(); const { invalidate, unmount } = mount();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Advance the owner fallback interval. */ () => vi.advanceTimersByTime(30_000));
  expect(invalidate).toHaveBeenCalledOnce(); expect(invalidate).toHaveBeenCalledWith({ queryKey: OWNER });
  unmount(); expect(vi.getTimerCount()).toBe(0);
});

it("stops the fallback only after a valid metadata row arrives and restores it on removal", /** Require valid replica metadata before relying on live updates. */ () => {
  vi.useFakeTimers();
  let listener!: (row: unknown) => void;
  state.replica = { materialize: /** Create a fresh metadata subscription. */ () => ({ addListener: /** Capture the metadata listener and supply its cleanup. */ (callback: typeof listener) => { listener = callback; return vi.fn(); }, destroy: vi.fn() }), connection: { state: { current: { name: "connected" }, subscribe: /** Supply connection subscription cleanup. */ () => vi.fn() } } };
  const { invalidate } = mount();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Deliver settings metadata to its subscription. */ () => listener({ id: "settings-id", dirty: false, updatedAt: 1, computedAt: 1 }));
  expect(vi.getTimerCount()).toBe(0); invalidate.mockClear();
  act(/** Advance the owner fallback interval. */ () => vi.advanceTimersByTime(60_000)); expect(invalidate).not.toHaveBeenCalled();
  act(/** Deliver removed settings metadata. */ () => listener(undefined)); expect(vi.getTimerCount()).toBe(1);
});

it("requires fresh metadata after owner changes and reconnects and ignores removed listeners", /** Reject old subscriptions until the current owner receives fresh metadata. */ () => {
  vi.useFakeTimers();
  const listeners: Array<(row: unknown) => void> = [];
  let connectionListener!: (state: { name: string }) => void;
  state.replica = {
    materialize: /** Create a fresh metadata subscription. */ () => ({ addListener: /** Capture the metadata listener and supply its cleanup. */ (callback: (row: unknown) => void) => { listeners.push(callback); return vi.fn(); }, destroy: vi.fn() }),
    connection: { state: { current: { name: "connected" }, subscribe: /** Capture connection transitions and supply cleanup. */ (callback: typeof connectionListener) => { connectionListener = callback; return vi.fn(); } } },
  };
  const { invalidate, rerender } = mount();
  act(/** Deliver settings metadata to its subscription. */ () => listeners[0]({ id: "settings-id", dirty: false, updatedAt: 1, computedAt: 1 }));
  expect(vi.getTimerCount()).toBe(0);
  const nextKey = [...OWNER, "next-owner"];
  rerender({ id: "next-id", key: nextKey }); invalidate.mockClear();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Deliver settings metadata to its subscription. */ () => listeners[0]({ id: "settings-id", dirty: true, updatedAt: 2, computedAt: 1 }));
  expect(invalidate).not.toHaveBeenCalled();
  act(/** Deliver settings metadata to its subscription. */ () => listeners[1]({ id: "next-id", dirty: false, updatedAt: 1, computedAt: 1 }));
  expect(invalidate).toHaveBeenLastCalledWith({ queryKey: nextKey }); expect(vi.getTimerCount()).toBe(0);
  act(/** Deliver a replica connection transition. */ () => connectionListener({ name: "disconnected" })); expect(vi.getTimerCount()).toBe(1);
  act(/** Deliver a replica connection transition. */ () => connectionListener({ name: "connected" })); expect(vi.getTimerCount()).toBe(1);
  invalidate.mockClear();
  act(/** Deliver settings metadata to its subscription. */ () => listeners[1]({ id: "next-id", dirty: true, updatedAt: 2, computedAt: 1 }));
  expect(invalidate).not.toHaveBeenCalled();
  act(/** Deliver settings metadata to its subscription. */ () => listeners[2]({ id: "next-id", dirty: false, updatedAt: 2, computedAt: 3 }));
  expect(vi.getTimerCount()).toBe(0); expect(invalidate).toHaveBeenLastCalledWith({ queryKey: nextKey });
});

it("shares one fallback interval across owners and invalidates only their model prefixes", /** Batch all waiting owners on the same thirty-second interval. */ () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const otherOwner = ["benchmarks", "owner", "leaderboard", "other-benchmark", "model-groups", "public"];
  const first = mount(client);
  const second = mount(client, "other-settings", otherOwner);
  expect(vi.getTimerCount()).toBe(1);
  act(/** Leave both owners untouched before the reconciliation deadline. */ () => vi.advanceTimersByTime(29_999));
  expect(first.invalidate).not.toHaveBeenCalled();
  act(/** Reconcile both mounted owner prefixes in one tick. */ () => vi.advanceTimersByTime(1));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }], [{ queryKey: otherOwner }]]);
  first.unmount(); first.invalidate.mockClear();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Continue reconciling the remaining owner. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: otherOwner }]]);
  second.unmount(); expect(vi.getTimerCount()).toBe(0);
});

it("deduplicates matching owner prefixes until their final subscriber unmounts", /** Keep duplicate mounts from multiplying invalidations or dropping their shared fallback. */ () => {
  vi.useFakeTimers();
  const first = mount();
  const second = mount(first.client, "settings-id", [...OWNER]);
  expect(vi.getTimerCount()).toBe(1);
  act(/** Reconcile duplicate owner subscriptions once. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }]]);
  first.unmount(); first.invalidate.mockClear();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Retain the second subscription after the first closes. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }]]);
  second.unmount(); expect(vi.getTimerCount()).toBe(0);
});

it("shares one timer across QueryClients and removes only the unmounted client", /** Reconcile identical prefixes once per cache while retaining other clients. */ () => {
  vi.useFakeTimers();
  const first = mount();
  const second = mount();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Reconcile both caches on one tick. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }]]);
  expect(second.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }]]);
  first.unmount(); first.invalidate.mockClear(); second.invalidate.mockClear();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Reconcile only the remaining cache. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate).not.toHaveBeenCalled();
  expect(second.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }]]);
  second.unmount(); expect(vi.getTimerCount()).toBe(0);
});

it.each(["disconnected", "needs-auth"] as const)("removes only ready owners and ignores obsolete metadata while other owners wait after %s", /** Restore shared fallback reconciliation when the replica loses connectivity or authorization. */ (connectionState) => {
  vi.useFakeTimers();
  const listeners: Array<(row: unknown) => void> = [];
  const connections = new Set<(state: { name: string }) => void>();
  state.replica = {
    materialize: /** Create independently observable owner metadata. */ () => ({ addListener: /** Retain listeners so obsolete deliveries can be tested. */ (callback: (row: unknown) => void) => { listeners.push(callback); return vi.fn(); }, destroy: vi.fn() }),
    connection: { state: { current: { name: "connected" }, subscribe: /** Track each hook's connection observer. */ (callback: (state: { name: string }) => void) => { connections.add(callback); return /** Remove the closing hook's observer. */ () => connections.delete(callback); } } },
  };
  const first = mount();
  const otherOwner = [...OWNER, "other-owner"];
  const second = mount(first.client, "other-settings", otherOwner);
  expect(vi.getTimerCount()).toBe(1);
  act(/** A mismatched row does not make the second owner ready. */ () => listeners[1]({ id: "settings-id" }));
  act(/** Stop fallback reconciliation for the first owner only. */ () => listeners[0]({ id: "settings-id" }));
  first.invalidate.mockClear();
  act(/** Reconcile the owner still waiting for its own row. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: otherOwner }]]);
  act(/** Stop the final waiting owner's fallback. */ () => listeners[1]({ id: "other-settings" }));
  expect(vi.getTimerCount()).toBe(0);
  act(/** Restore the first owner's fallback after revocation. */ () => listeners[0](undefined));
  first.invalidate.mockClear();
  act(/** Reconcile the revoked owner only. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }]]);
  act(/** Restore fallback for both owners when the replica connection becomes unavailable. */ () => { for (const listener of connections) listener({ name: connectionState }); });
  expect(vi.getTimerCount()).toBe(1);
  first.invalidate.mockClear();
  act(/** Reconcile both owner REST prefixes while the replica remains unavailable. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }], [{ queryKey: otherOwner }]]);
  act(/** Require new metadata subscriptions on reconnect. */ () => { for (const listener of connections) listener({ name: "connected" }); });
  first.invalidate.mockClear();
  act(/** Ignore ready rows delivered by subscriptions closed while unavailable. */ () => { listeners[0]({ id: "settings-id" }); listeners[1]({ id: "other-settings" }); });
  expect(first.invalidate).not.toHaveBeenCalled();
  act(/** Keep both current owners waiting after obsolete metadata arrives. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: OWNER }], [{ queryKey: otherOwner }]]);
  act(/** Accept the first owner's new metadata without releasing the other owner. */ () => listeners[2]({ id: "settings-id" }));
  first.unmount(); first.invalidate.mockClear();
  expect(vi.getTimerCount()).toBe(1);
  act(/** Continue reconciling the second owner after the first closes. */ () => vi.advanceTimersByTime(30_000));
  expect(first.invalidate.mock.calls).toEqual([[{ queryKey: otherOwner }]]);
  second.unmount(); expect(vi.getTimerCount()).toBe(0); expect(connections.size).toBe(0);
});
