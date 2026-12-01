import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { addPendingWrite, applyPending, clearPendingWrites, expiredWrites, PENDING_WRITE_MS, pendingWrites, usePendingWrites, useWriteExpired, writeConfirmed } from "./pending-writes";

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

it("asks REST after an unmatched one shot until the replica confirms it", /** Expiry falls back; a matching value recovers. */ () => {
  vi.useFakeTimers();
  const { result, rerender } = renderHook(/** Render the expiry view for a replica value. */ ({ replica }) => useWriteExpired("probe", replica), {
    initialProps: { replica: 1 },
  });
  act(/** Start a write the replica does not show yet. */ () => addPendingWrite("probe", {
    apply: /** Keep the value. */ (value: number) => value,
    matches: /** The replica holds two. */ (replica) => replica === 2,
  }));
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  expect(expiredWrites("probe")).toHaveLength(1);
  expect(result.current).toBe(true);
  rerender({ replica: 2 });
  expect(result.current).toBe(false);
});

it("ignores a late answer from a request that started earlier", /** Request order beats response order. */ () => {
  addPendingWrite("probe", { subject: "row", sequence: 2, apply: /** Hide the row. */ () => 0, matches: /** The row is gone. */ (replica) => replica === 0 });
  addPendingWrite("probe", { subject: "row", sequence: 1, apply: /** Show the row. */ () => 1, matches: /** The row is present. */ (replica) => replica === 1 });
  expect(pendingWrites<number>("probe")).toHaveLength(1);
  expect(applyPending(5, pendingWrites<number>("probe"))).toBe(0);
});

it("holds a remove over a stale absence until its deadline", /** A pre-connect snapshot is not the removal. */ () => {
  vi.useFakeTimers();
  addPendingWrite("probe", { subject: "row", sequence: 1, apply: /** Show the row. */ () => 1, matches: /** Away from the removed state. */ () => false });
  addPendingWrite("probe", { subject: "row", sequence: 2, apply: /** Hide the row. */ () => 0, matches: /** The row is gone. */ () => false });
  expect(pendingWrites<number>("probe")).toHaveLength(1);
  expect(applyPending(5, pendingWrites<number>("probe"))).toBe(0);
  vi.advanceTimersByTime(PENDING_WRITE_MS);
  expect(pendingWrites("probe")).toHaveLength(0);
});

it("keeps a write over a replica row it did not write", /** Another tab's row is not this write's commit. */ () => {
  addPendingWrite("profile", {
    apply: /** Keep the saved profile. */ () => ({ firstName: "Saved" }),
    matches: /** The replica shows the saved profile. */ (replica) =>
      !!replica && typeof replica === "object"
      && (replica as { firstName?: string }).firstName === "Saved",
  });
  const { result, rerender } = renderHook(/** Render pending writes for a replica snapshot. */ ({ replica }) => usePendingWrites<{ firstName: string }>("profile", replica), {
    initialProps: { replica: { firstName: "Other" } },
  });
  expect(result.current).toHaveLength(1);
  rerender({ replica: { firstName: "Saved" } });
  expect(result.current).toHaveLength(0);
});

it("does not supersede on a replica change before the one shot ends", /** Baseline is the expiry snapshot, not the write time. */ () => {
  vi.useFakeTimers();
  addPendingWrite("profile", {
    apply: /** Keep the saved profile. */ () => ({ firstName: "Saved" }),
    matches: /** The replica shows the saved profile. */ (replica) => !!replica && typeof replica === "object"
      && (replica as { firstName?: string }).firstName === "Saved",
    supersedes: /** A defined previous row that changed is newer. */ (previous, replica) => previous !== undefined && previous !== replica,
  });
  const { result, rerender } = renderHook(/** Render the expiry flag for a replica snapshot. */ ({ replica }) => useWriteExpired("profile", replica), {
    initialProps: { replica: { firstName: "Stale" } },
  });
  rerender({ replica: { firstName: "Earlier" } });
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  expect(result.current).toBe(true);
  rerender({ replica: { firstName: "Later" } });
  expect(result.current).toBe(false);
});

it("records confirmed presence when an expired add matches", /** A later remove can trust an expired add's seen row. */ () => {
  vi.useFakeTimers();
  addPendingWrite("repos", {
    subject: "source:x",
    kind: "add",
    apply: /** Keep the shown rows. */ (rows) => rows,
    matches: /** The replica shows the added source. */ (replica) => replica === "seen",
  });
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  renderHook(/** Render the expiry flag for the added source. */ () => useWriteExpired("repos", "seen"));
  expect(writeConfirmed("repos", "source:x")).toBe(true);
});

it("waits for a defined replica before taking the expiry baseline", /** An absent row cannot be a supersession baseline. */ () => {
  vi.useFakeTimers();
  addPendingWrite("profile", {
    apply: /** Keep the saved profile. */ () => ({ firstName: "Saved" }),
    matches: /** The replica shows the saved profile. */ (replica) => !!replica && typeof replica === "object"
      && (replica as { firstName?: string }).firstName === "Saved",
    supersedes: /** A defined previous row that changed is newer. */ (previous, replica) => previous !== undefined && previous !== replica,
  });
  const { result, rerender } = renderHook(/** Render the expiry flag for a replica snapshot. */ ({ replica }) => useWriteExpired("profile", replica), {
    initialProps: { replica: undefined as { firstName: string } | undefined },
  });
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  expect(result.current).toBe(true);
  rerender({ replica: { firstName: "Other" } });
  expect(result.current).toBe(true);
  rerender({ replica: { firstName: "Later" } });
  expect(result.current).toBe(false);
});

it("ends an expired write when the replica changes to a newer answer", /** A superseding commit ends the REST fallback. */ () => {
  vi.useFakeTimers();
  addPendingWrite("profile", {
    apply: /** Keep the saved profile. */ () => ({ firstName: "Saved" }),
    matches: /** The replica shows the saved profile. */ (replica) => !!replica && typeof replica === "object"
      && (replica as { firstName?: string }).firstName === "Saved",
    supersedes: /** A defined previous row that changed is newer than the expired answer. */ (previous, replica) => previous !== undefined && previous !== replica,
  });
  const { result, rerender } = renderHook(/** Render the expiry flag for a replica snapshot. */ ({ replica }) => useWriteExpired("profile", replica), {
    initialProps: { replica: { firstName: "Stale" } },
  });
  act(/** End its one shot. */ () => vi.advanceTimersByTime(PENDING_WRITE_MS));
  expect(result.current).toBe(true);
  rerender({ replica: { firstName: "Other" } });
  expect(result.current).toBe(false);
});
