import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { type ReactNode } from "react";
import { useModelGroupFreshness } from "./leaderboard-model-group-freshness";

const state = vi.hoisted(() => ({ replica: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({ useZeroReadClient: () => state.replica, zeroReadQueries: { modelGroupSettings: { get: (args: unknown) => args } } }));
const OWNER = ["custom-benchmarks", "owner", "leaderboard", "benchmark", "model-groups", "custom"];

/** Mount a single owner subscription with observable invalidations. */
function mount() {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const hook = renderHook(({ id, key }) => useModelGroupFreshness(id, key), { initialProps: { id: "settings-id", key: OWNER }, wrapper: /** Provide the same query owner as the mounted page. */ ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
  return { ...hook, invalidate };
}

afterEach(() => { cleanup(); vi.useRealTimers(); state.replica = undefined; });

it("invalidates one owner on dirty, updated and computed metadata and releases the subscription", () => {
  let listener!: (row: unknown) => void;
  const unsubscribe = vi.fn(); const destroy = vi.fn();
  const materialize = vi.fn(() => ({ addListener: (callback: typeof listener) => { listener = callback; return unsubscribe; }, destroy }));
  state.replica = { materialize, connection: { state: { current: { name: "connected" }, subscribe: () => vi.fn() } } };
  const { invalidate, unmount } = mount();
  expect(materialize).toHaveBeenCalledWith({ settingsId: "settings-id" }, { ttl: 60 });
  const clean = { id: "settings-id", dirty: false, updatedAt: 1, computedAt: 1 };
  act(() => listener(clean)); act(() => listener(clean));
  expect(invalidate).toHaveBeenCalledTimes(1);
  act(() => listener({ ...clean, dirty: true, updatedAt: 2 }));
  act(() => listener({ ...clean, updatedAt: 2, computedAt: 3 }));
  act(() => listener(undefined));
  expect(invalidate).toHaveBeenCalledTimes(4);
  expect(invalidate).toHaveBeenLastCalledWith({ queryKey: OWNER });
  unmount(); expect(unsubscribe).toHaveBeenCalledOnce(); expect(destroy).toHaveBeenCalledOnce();
});

it("uses one batched fallback timer for the owner and stops it on unmount", () => {
  vi.useFakeTimers(); const { invalidate, unmount } = mount();
  expect(vi.getTimerCount()).toBe(1);
  act(() => vi.advanceTimersByTime(30_000));
  expect(invalidate).toHaveBeenCalledOnce(); expect(invalidate).toHaveBeenCalledWith({ queryKey: OWNER });
  unmount(); expect(vi.getTimerCount()).toBe(0);
});

it("stops the fallback only after a valid metadata row arrives and restores it on removal", () => {
  vi.useFakeTimers();
  let listener!: (row: unknown) => void;
  state.replica = { materialize: () => ({ addListener: (callback: typeof listener) => { listener = callback; return vi.fn(); }, destroy: vi.fn() }), connection: { state: { current: { name: "connected" }, subscribe: () => vi.fn() } } };
  const { invalidate } = mount();
  expect(vi.getTimerCount()).toBe(1);
  act(() => listener({ id: "settings-id", dirty: false, updatedAt: 1, computedAt: 1 }));
  expect(vi.getTimerCount()).toBe(0); invalidate.mockClear();
  act(() => vi.advanceTimersByTime(60_000)); expect(invalidate).not.toHaveBeenCalled();
  act(() => listener(undefined)); expect(vi.getTimerCount()).toBe(1);
});

it("requires fresh metadata after owner changes and reconnects and ignores removed listeners", () => {
  vi.useFakeTimers();
  const listeners: Array<(row: unknown) => void> = [];
  let connectionListener!: (state: { name: string }) => void;
  state.replica = {
    materialize: () => ({ addListener: (callback: (row: unknown) => void) => { listeners.push(callback); return vi.fn(); }, destroy: vi.fn() }),
    connection: { state: { current: { name: "connected" }, subscribe: (callback: typeof connectionListener) => { connectionListener = callback; return vi.fn(); } } },
  };
  const { invalidate, rerender } = mount();
  act(() => listeners[0]({ id: "settings-id", dirty: false, updatedAt: 1, computedAt: 1 }));
  expect(vi.getTimerCount()).toBe(0);
  const nextKey = [...OWNER, "next-owner"];
  rerender({ id: "next-id", key: nextKey }); invalidate.mockClear();
  expect(vi.getTimerCount()).toBe(1);
  act(() => listeners[0]({ id: "settings-id", dirty: true, updatedAt: 2, computedAt: 1 }));
  expect(invalidate).not.toHaveBeenCalled();
  act(() => listeners[1]({ id: "next-id", dirty: false, updatedAt: 1, computedAt: 1 }));
  expect(invalidate).toHaveBeenLastCalledWith({ queryKey: nextKey }); expect(vi.getTimerCount()).toBe(0);
  act(() => connectionListener({ name: "disconnected" })); expect(vi.getTimerCount()).toBe(1);
  act(() => connectionListener({ name: "connected" })); expect(vi.getTimerCount()).toBe(1);
  invalidate.mockClear();
  act(() => listeners[1]({ id: "next-id", dirty: true, updatedAt: 2, computedAt: 1 }));
  expect(invalidate).not.toHaveBeenCalled();
  act(() => listeners[2]({ id: "next-id", dirty: false, updatedAt: 2, computedAt: 3 }));
  expect(vi.getTimerCount()).toBe(0); expect(invalidate).toHaveBeenLastCalledWith({ queryKey: nextKey });
});
