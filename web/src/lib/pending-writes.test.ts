import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { addPendingWrite, applyPending, clearPendingWrites, PENDING_WRITE_MS, pendingWrites, usePendingWrites } from "./pending-writes";

beforeEach(() => clearPendingWrites());
afterEach(() => { vi.useRealTimers(); });

it("applies a write and ends its one shot at the deadline", /** Apply, then expire at the one shot. */ () => {
  vi.useFakeTimers();
  addPendingWrite("probe", { apply: (value: number) => value + 1, matches: () => false });
  expect(applyPending(1, pendingWrites<number>("probe"))).toBe(2);
  vi.advanceTimersByTime(PENDING_WRITE_MS);
  expect(pendingWrites("probe")).toHaveLength(0);
});

it("drops a write once the replica matches it", /** A matching replica ends the override. */ () => {
  addPendingWrite("probe", { apply: (value: number) => value + 1, matches: (replica) => replica === 2 });
  const { result } = renderHook(() => usePendingWrites<number>("probe", 2));
  expect(result.current).toHaveLength(0);
  expect(pendingWrites("probe")).toHaveLength(0);
});

it("replaces an earlier write for the same row", /** A revoke supersedes the create it follows. */ () => {
  addPendingWrite("probe", { subject: "row", apply: (value: number) => value + 1, matches: () => false });
  addPendingWrite("probe", { subject: "row", apply: (value: number) => value * 10, matches: () => false });
  const writes = pendingWrites<number>("probe");
  expect(writes).toHaveLength(1);
  expect(applyPending(1, writes)).toBe(10);
});
