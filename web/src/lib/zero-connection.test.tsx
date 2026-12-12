import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { resetVisibility, showDocument } from "@/test/visibility";
import {
  ZERO_PENDING, ZERO_WAIT_DEADLINE_MS, ZeroReadStartingContext, useZeroConnection, useZeroConnectionWait, useZeroPendingDeadline, useZeroSlow,
  type ZeroConnectionState,
} from "./zero-connection";

// Review finding (inline `it`, `beforeEach` and `renderHook` callbacks carry no docstring), shown invalid: each is an argument read in place,
// as in `zero-leaderboard-page.test.tsx`; the named helper below has one (Code rule 1).
beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); resetVisibility(); });

/** Advance the fake clock by *ms*, letting the state its timers set settle. */
const elapse = (ms: number) => act(() => { vi.advanceTimersByTime(ms); });

it("says nothing before the deadline, then the reason and the time waited, once", () => {
  const { result } = renderHook(() => useZeroSlow(true, "runs"));
  elapse(ZERO_WAIT_DEADLINE_MS - 1);
  expect(result.current).toBeUndefined();
  elapse(1);
  expect(result.current).toEqual({ reason: "slow", waitedMs: ZERO_WAIT_DEADLINE_MS });
  const first = result.current;
  elapse(10 * ZERO_WAIT_DEADLINE_MS);
  expect(result.current).toBe(first);
});

it("leaves no timer and no fallback when rows end the wait before the deadline", () => {
  const { result, rerender } = renderHook(({ waiting }) => useZeroSlow(waiting, "runs"), { initialProps: { waiting: true } });
  elapse(ZERO_WAIT_DEADLINE_MS - 1);
  rerender({ waiting: false });
  expect(vi.getTimerCount()).toBe(0);
  elapse(ZERO_WAIT_DEADLINE_MS);
  expect(result.current).toBeUndefined();
});

it("clears its timer when the read unmounts during the wait", () => {
  const view = renderHook(() => useZeroSlow(true, "runs"));
  expect(vi.getTimerCount()).toBe(1);
  view.unmount();
  expect(vi.getTimerCount()).toBe(0);
});

it("gives each read its own deadline: a new key starts the wait again, with no render that says slow", () => {
  const rendered: unknown[] = [];
  const { result, rerender } = renderHook(({ key }) => { const slow = useZeroSlow(true, key); rendered.push(slow); return slow; }, { initialProps: { key: "a" } });
  elapse(ZERO_WAIT_DEADLINE_MS);
  expect(result.current).toBeDefined();
  rendered.length = 0;
  rerender({ key: "b" });
  expect(rendered.length).toBeGreaterThan(0);
  expect(rendered.every((slow) => slow === undefined)).toBe(true);
  expect(result.current).toBeUndefined();
  elapse(ZERO_WAIT_DEADLINE_MS - 1);
  expect(result.current).toBeUndefined();
  elapse(1);
  expect(result.current).toMatchObject({ reason: "slow" });
});

it("starts a fresh wait each time the same read goes pending again", () => {
  const { result, rerender } = renderHook(({ waiting }) => useZeroSlow(waiting, "runs"), { initialProps: { waiting: true } });
  elapse(ZERO_WAIT_DEADLINE_MS);
  expect(result.current).toBeDefined();
  rerender({ waiting: false });
  rerender({ waiting: true });
  expect(result.current).toBeUndefined();
  elapse(ZERO_WAIT_DEADLINE_MS - 1);
  expect(result.current).toBeUndefined();
});

it("turns a pending answer into REST's undefined past the deadline and passes every other answer through", () => {
  const { result, rerender } = renderHook(({ answer }: { answer: string | typeof ZERO_PENDING }) => useZeroPendingDeadline(answer, "runs"), { initialProps: { answer: ZERO_PENDING } });
  expect(result.current).toBe(ZERO_PENDING);
  elapse(ZERO_WAIT_DEADLINE_MS - 1);
  expect(result.current).toBe(ZERO_PENDING);
  elapse(1);
  expect(result.current).toBeUndefined();
  rerender({ answer: "rows" });
  expect(result.current).toBe("rows");
});

/** A client whose published connection state the test sets, as Zero's `connection.state` publishes it. */
function fakeClient(initial: ZeroConnectionState = { name: "connecting" }) {
  const listeners = new Set<(state: ZeroConnectionState) => void>();
  const state = {
    current: initial,
    /** Add *listener* for each published state, returning its removal. */
    subscribe(listener: (state: ZeroConnectionState) => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
  };
  return {
    connection: { state },
    /** Set *next* as the current state and hand it to every listener. */
    publish(next: ZeroConnectionState) { act(() => { state.current = next; for (const listener of listeners) listener(next); }); },
  };
}

it("keeps REST through a retry once an attempt has failed (STA-313: each 5 s retry blanked the page)", () => {
  const client = fakeClient();
  const { result } = renderHook(() => useZeroConnection(client));
  expect(result.current.answering).toBe(true);
  client.publish({ name: "connecting", reason: "AbruptClose" });
  expect(result.current.answering).toBe(false);
  // Zero 1.12 publishes each retry as `connecting` with the failed attempt's reason cleared.
  client.publish({ name: "connecting" });
  expect(result.current.answering).toBe(false);
});

it("answers again once a client that failed connects", () => {
  const client = fakeClient();
  const { result } = renderHook(() => useZeroConnection(client));
  client.publish({ name: "connecting", reason: "ConnectTimeout" });
  client.publish({ name: "connecting" });
  client.publish({ name: "connected" });
  expect(result.current).toMatchObject({ connected: true, answering: true });
});

it("starts a fresh client unlatched, so the next client's first attempt is awaited", () => {
  const failed = fakeClient();
  const { result, rerender } = renderHook(({ client }) => useZeroConnection(client), { initialProps: { client: failed } });
  failed.publish({ name: "connecting", reason: "AbruptClose" });
  expect(result.current.answering).toBe(false);
  rerender({ client: fakeClient() });
  expect(result.current.answering).toBe(true);
});

it("keeps REST for a read that mounts during a failed client's retry", () => {
  const client = fakeClient();
  renderHook(() => useZeroConnection(client));
  client.publish({ name: "connecting", reason: "AbruptClose" });
  client.publish({ name: "connecting" });
  const answers: boolean[] = [];
  renderHook(() => { const connection = useZeroConnection(client); answers.push(connection.answering); return connection; });
  expect(answers.length).toBeGreaterThan(0);
  expect(answers.every((answering) => !answering)).toBe(true);
});

it("waits for nothing in a hidden tab whose client has not connected, and waits again once the tab is shown", () => {
  showDocument("hidden");
  const client = fakeClient();
  const { result } = renderHook(() => useZeroConnectionWait(client));
  expect(result.current).toMatchObject({ wait: false, hidden: true });
  showDocument("visible");
  expect(result.current).toMatchObject({ wait: true, hidden: false });
});

it("waits for nothing in a hidden tab while the provider is still starting its client", () => {
  showDocument("hidden");
  /** Say a client is on its way, as `ZeroReadProvider` does while it mints a token. */
  const starting = ({ children }: { children: ReactNode }) => <ZeroReadStartingContext.Provider value>{children}</ZeroReadStartingContext.Provider>;
  const { result } = renderHook(() => useZeroConnectionWait(undefined), { wrapper: starting });
  expect(result.current).toMatchObject({ wait: false, hidden: true });
});

it("keeps a connected client awaited in a hidden tab, from a read's first render", () => {
  const client = fakeClient({ name: "connected" });
  const { result } = renderHook(() => useZeroConnectionWait(client));
  showDocument("hidden");
  expect(result.current).toMatchObject({ wait: true, hidden: false });
  const waits: boolean[] = [];
  renderHook(() => { const connection = useZeroConnectionWait(client); waits.push(connection.wait); return connection; });
  expect(waits.length).toBeGreaterThan(0);
  expect(waits.every(Boolean)).toBe(true);
});

it("reports a failed client in a hidden tab as not answering, since showing the tab would not make it answer", () => {
  showDocument("hidden");
  const client = fakeClient({ name: "connecting", reason: "AbruptClose" });
  const { result } = renderHook(() => useZeroConnectionWait(client));
  expect(result.current).toMatchObject({ wait: false, hidden: false });
});
