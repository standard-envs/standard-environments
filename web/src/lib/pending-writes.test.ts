import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { addPendingWrite, applyPending, clearPendingWrites, PENDING_WRITE_MS, pendingWrites, usePendingWrites } from "./pending-writes";

beforeEach(/** Start each test with no pending writes. */ () => clearPendingWrites());
afterEach(/** Restore real timers. */ () => { vi.useRealTimers(); });

it("applies a write and ends its one shot at the deadline", /** Apply, then expire at the one shot. */ () => {
  vi.useFakeTimers();
  addPendingWrite("probe", {
    apply: /** Add one to the shown value. */ (value: number) => value + 1,
    matches: /** Never matches in this test. */ () => false,
  });
  expect(applyPending(1, pendingWrites<number>("probe"))).toBe(2);
  vi.advanceTimersByTime(PENDING_WRITE_MS);
  expect(pendingWrites("probe")).toHaveLength(0);
});

it("drops a write once the replica matches it", /** A matching replica ends the override. */ () => {
  addPendingWrite("probe", {
    apply: /** Add one to the shown value. */ (value: number) => value + 1,
    matches: /** The replica holds two. */ (replica) => replica === 2,
  });
  const { result } = renderHook(() => usePendingWrites<number>("probe", 2));
  expect(result.current).toHaveLength(0);
  expect(pendingWrites("probe")).toHaveLength(0);
});

it("replaces an earlier write for the same row", /** A revoke supersedes the create it follows. */ () => {
  addPendingWrite("probe", {
    subject: "row",
    apply: /** The first write adds one. */ (value: number) => value + 1,
    matches: /** Never matches in this test. */ () => false,
  });
  addPendingWrite("probe", {
    subject: "row",
    apply: /** The later write multiplies. */ (value: number) => value * 10,
    matches: /** Never matches in this test. */ () => false,
  });
  const writes = pendingWrites<number>("probe");
  expect(writes).toHaveLength(1);
  expect(applyPending(1, writes)).toBe(10);
});

it("shows a write added while a hook is mounted", /** The store wakes the mounted hook. */ () => {
  const { result } = renderHook(() => usePendingWrites<number>("probe", []));
  expect(result.current).toHaveLength(0);
  act(/** Add the write inside React's batch. */ () => addPendingWrite("probe", { apply: /** Add one to the shown value. */ (value: number) => value + 1, matches: /** Never matches in this test. */ () => false }));
  expect(result.current).toHaveLength(1);
});
