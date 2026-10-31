import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { type ReactNode } from "react";
import { useModelGroupFreshness } from "./leaderboard-model-group-freshness";

const state = vi.hoisted(/** Share a mutable replica fixture with the mocked module. */ () => ({ replica: undefined as unknown }));
vi.mock("@/lib/zero-reads", /** Replace Zero reads with an observable replica fixture. */ () => ({ useZeroReadClient: /** Expose the current replica fixture. */ () => state.replica, zeroReadQueries: { modelGroupSettings: { get: /** Retain the metadata query arguments. */ (args: unknown) => args } } }));
const OWNER = ["custom-benchmarks", "owner", "leaderboard", "benchmark", "model-groups", "custom"];

/** Mount a single owner subscription with observable invalidations. */
function mount() {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const hook = renderHook(/** Subscribe the hook to the current settings owner. */ ({ id, key }) => useModelGroupFreshness(id, key), { initialProps: { id: "settings-id", key: OWNER }, wrapper: /** Provide the same query owner as the mounted page. */ ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
  return { ...hook, invalidate };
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

it("uses one batched fallback timer for the owner and stops it on unmount", /** Keep one fallback interval per mounted owner. */ () => {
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
