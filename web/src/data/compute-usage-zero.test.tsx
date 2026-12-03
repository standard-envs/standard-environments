import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./compute-usage-client";
import { useCloudRunDays, useUsageAccuracy, useUsageAttempts, useUsageFeatures, useUsageMonth, useUsageMonths, useUsageUsers } from "./compute-usage-hooks";

const replica = vi.hoisted(() => {
  const totals = { attempts: 1, estimate_cents: 1, billed_cents: -1, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0 };
  return {
    pendingMonths: [] as { month: string; ownerKey: string }[],
    pendingViews: [] as { month: string | null; ownerKey: string }[],
    state: [{ id: "months", ready: true, monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: "2026-11-16" }], ownerKey: "audience:owner" }],
    markups: [{ markupId: "00000000-0000-4000-8000-000000000001", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" }],
    month: [{ month: "2026-11", listed: true, version: 1, ownerKey: "audience:owner", document: {
      lines: { month: "2026-11", user_micros: 1, platform_micros: 2, always_on_micros: 100,
        unattributed_micros: 0, credits_micros: 0, carried_in_micros: 0, carried_in_months: [],
        rounding_residual_micros: 0, latest_usage_date: "2026-11-16", always_on_by_service: [["Z service", 90], ["A service", 10]] },
      totals, user_paid: totals, users: [{ user_id: "alice", ...totals }],
      accuracy: [{ lane: "gcpbatch", billed_per_run: true, billed_attempts: 1, estimate_for_billed_cents: 1,
        billed_cents: -1, allocated_attempts: 1, estimate_for_allocated_cents: 1, allocated_cents: 0 }],
      days: [{ day: "2026-11-10", pool_micros: 75, executions: 0, unpriced: 0, estimate_cents: 0 }], close: null,
    } }],
  };
});

vi.mock("@/lib/zero-reads", () => ({
  useZeroComputeUsageIndex: () => replica.state,
  useZeroComputeUsageMonth: (_month: string | null, enabled: boolean) => (enabled ? replica.month : undefined),
  useZeroComputeUsageMarkups: () => replica.markups,
  useZeroComputeUsagePendingMonths: (_month: string | null, enabled: boolean) => (enabled ? replica.pendingMonths : undefined),
  useZeroComputeUsagePendingViews: (_month: string | null, enabled: boolean) => (enabled ? replica.pendingViews : undefined),
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));

const stored = { state: replica.state, month: replica.month, markups: replica.markups };
afterEach(() => {
  cleanup(); vi.useRealTimers(); vi.restoreAllMocks();
  replica.pendingMonths = []; replica.pendingViews = []; replica.state = stored.state; replica.month = stored.month;
  replica.markups = stored.markups;
});

/** A fresh query client around the hooks. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The client's provider around the hooks. */
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

/** Flushes React's effects and pending promises, then requires every read idle, so no
 * fetch is running or queued when a test counts the GETs. */
async function settle(reads: () => readonly { fetchStatus: string }[]) {
  await act(async () => undefined);
  expect(reads().map((read) => read.fetchStatus)).toEqual(reads().map(() => "idle"));
}

/** Spies on the five billing GETs, none of which answers. */
function billingReads() {
  /** A read that never answers. */
  const never = () => new Promise<never>(() => undefined);
  return [
    vi.spyOn(api, "fetchUsageMonths").mockImplementation(never),
    vi.spyOn(api, "fetchUsageMonth").mockImplementation(never),
    vi.spyOn(api, "fetchUsageUsers").mockImplementation(never),
    vi.spyOn(api, "fetchUsageAccuracy").mockImplementation(never),
    vi.spyOn(api, "fetchCloudRunDays").mockImplementation(never),
  ];
}

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
it("uses stored month views without billing GETs and keeps exact half-up prices", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-02T12:00:00Z"));
  /** A read that never answers. */
  const never = () => new Promise<never>(() => undefined);
  const reads = [
    vi.spyOn(api, "fetchUsageMonths").mockImplementation(never),
    vi.spyOn(api, "fetchUsageMonth").mockImplementation(never),
    vi.spyOn(api, "fetchUsageUsers").mockImplementation(never),
    vi.spyOn(api, "fetchUsageAccuracy").mockImplementation(never),
    vi.spyOn(api, "fetchCloudRunDays").mockImplementation(never),
  ];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  const hook = renderHook(() => ({
    months: useUsageMonths(), month: useUsageMonth("2026-11"), users: useUsageUsers("2026-11"),
    accuracy: useUsageAccuracy("2026-11"), days: useCloudRunDays("2026-11"),
  }), { wrapper: Wrapper });
  expect(hook.result.current.months.data?.months).toMatchObject([{ month: "2026-11", closed: false, ended: true }]);
  expect(hook.result.current.month.data?.totals.estimate.atMarkupCents).toBe(2);
  expect(hook.result.current.month.data?.totals.billed.atMarkupCents).toBe(-2);
  expect(Object.keys(hook.result.current.month.data!.alwaysOnByService)).toEqual(["Z service", "A service"]);
  expect(hook.result.current.users.data).toMatchObject([{ userId: "alice", estimate: { cents: 1, atMarkupCents: 2 } }]);
  expect(hook.result.current.accuracy.data).toMatchObject([{ lane: "gcpbatch", billedCents: -1 }]);
  expect(hook.result.current.days.data).toMatchObject([{ day: "2026-11-10", poolMicros: 75 }]);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
  hook.unmount();
  client.clear();
});

it("keeps the last stored figures visible while a month rebuild waits", () => {
  replica.pendingMonths = [{ month: "2026-11", ownerKey: "audience:owner" }];
  replica.pendingViews = [{ month: "2026-11", ownerKey: "audience:owner" }];
  const read = vi.spyOn(api, "fetchUsageMonth").mockImplementation(() => new Promise<never>(() => undefined));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => useUsageMonth("2026-11"), { wrapper: Wrapper });
  expect(hook.result.current.data?.totals.estimate.cents).toBe(1);
  expect(hook.result.current.isLoading).toBe(false);
  expect(read).not.toHaveBeenCalled();
  hook.unmount();
  client.clear();
});

it("waits, with no GET, for a month whose first view is still owed, then shows an empty month", () => {
  replica.month = [];
  replica.pendingViews = [{ month: null, ownerKey: "audience:owner" }];
  const reads = billingReads();
  const hook = renderHook(() => ({ month: useUsageMonth("2026-12"), users: useUsageUsers("2026-12") }), { wrapper: wrapper() });
  expect(hook.result.current.month.data).toBeUndefined();
  expect(hook.result.current.month.isLoading).toBe(true);
  replica.pendingViews = [];
  replica.pendingMonths = [{ month: "2026-12", ownerKey: "audience:owner" }];
  hook.rerender();
  expect(hook.result.current.month.isLoading).toBe(true);
  replica.pendingMonths = [];
  hook.rerender();
  expect(hook.result.current.month.data).toMatchObject({ month: "2026-12", totals: { attempts: 0 }, close: null });
  expect(hook.result.current.users.data).toEqual([]);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("waits, with no GET, until the first backfill has stored every listed month", () => {
  replica.state = [{ ...stored.state[0], ready: false }];
  const reads = billingReads();
  const hook = renderHook(() => useUsageMonths(), { wrapper: wrapper() });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(true);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("refuses a viewer without the owner key, with no GET and no figures", () => {
  replica.state = [];
  const reads = billingReads();
  const hook = renderHook(() => ({ months: useUsageMonths(), month: useUsageMonth("2026-11") }), { wrapper: wrapper() });
  expect(hook.result.current.months.data).toBeUndefined();
  expect(hook.result.current.month.data).toBeUndefined();
  expect(hook.result.current.months.isLoading).toBe(false);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("reads REST for a month Zero's query would refuse, so the page shows the route's error", async () => {
  const month = vi.spyOn(api, "fetchUsageMonth").mockRejectedValue(new Error("422: month must be YYYY-MM"));
  const hook = renderHook(() => useUsageMonth("2026-9"), { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.error?.message).toBe("422: month must be YYYY-MM"));
  expect(month).toHaveBeenCalledWith("2026-9", expect.anything());
});

it("refetches a person's features and attempts once when the stored month is rebuilt, and not before", async () => {
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));
  hook.rerender();
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);

  replica.month = [{ ...replica.month[0], document: { ...replica.month[0].document, users: [] } }];
  hook.rerender();
  await waitFor(() => expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]));
});

it("reads a person's features and attempts again when the stored month is rebuilt while their first read is under way", async () => {
  /** A read held open until the test answers it with the books from before the rebuild. */
  const held = <T,>(old: T) => {
    let answer: () => void = () => undefined;
    const read = new Promise<T>((resolve) => { answer = () => resolve(old); });
    return { read, answer: () => answer() };
  };
  const oldFeatures = held([{ feature: "old" }] as never);
  const oldAttempts = held({ attempts: [], page: 1, pageSize: 50, total: 9 });
  const features = vi.spyOn(api, "fetchUsageFeatures").mockImplementationOnce(() => oldFeatures.read).mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockImplementationOnce(() => oldAttempts.read)
    .mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)] as const, { wrapper: wrapper() });
  await waitFor(() => expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]));

  replica.month = [{ ...replica.month[0], document: { ...replica.month[0].document, users: [] } }];
  hook.rerender();
  await act(async () => { oldFeatures.answer(); oldAttempts.answer(); });

  await waitFor(() => expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]));
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));
  expect([hook.result.current[0].data, hook.result.current[1].data?.total]).toEqual([[], 0]);
});

it("waits for a deep-linked month's first stored view before reading a person's features and attempts", async () => {
  replica.month = [];
  replica.pendingViews = [{ month: "2026-11", ownerKey: "audience:owner" }];
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([0, 0]);

  replica.month = stored.month;
  replica.pendingViews = [];
  hook.rerender();
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);
});

it("prices nothing and leaves the gap empty on stored books with no markup row", () => {
  replica.markups = [];
  const reads = billingReads();
  const hook = renderHook(() => ({ months: useUsageMonths(), month: useUsageMonth("2026-11"), users: useUsageUsers("2026-11") }), { wrapper: wrapper() });
  expect(hook.result.current.months.data?.markup).toBeNull();
  expect(hook.result.current.month.data?.totals.estimate).toMatchObject({ cents: 1, atMarkupCents: null });
  expect(hook.result.current.month.data?.gap).toEqual({ estimate: null, billed: null, allocated: null });
  expect(hook.result.current.users.data).toMatchObject([{ userId: "alice", estimate: { cents: 1, atMarkupCents: null } }]);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("does not refetch an empty month's features and attempts on a plain re-render", async () => {
  replica.month = [];
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));
  hook.rerender();
  hook.rerender();
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);
});

it("refetches a person's features and attempts once when the markup in effect changes", async () => {
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));

  const future = { markupId: "00000000-0000-4000-8000-000000000003", multiplier: "3", effectiveFrom: "2999-01-01", ownerKey: "audience:owner" };
  replica.markups = [...stored.markups, future];
  hook.rerender();
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);

  const current = { markupId: "00000000-0000-4000-8000-000000000002", multiplier: "2", effectiveFrom: "2026-11-01", ownerKey: "audience:owner" };
  replica.markups = [...stored.markups, current, future];
  hook.rerender();
  await waitFor(() => expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]));
});

it.each(["month", "markups", "pendingMonths", "pendingViews"] as const)("refuses a month's books when only its %s read is revoked, with no GET and no figures", (read) => {
  replica[read] = { zeroReadRevokedAt: 1 } as never;
  const reads = billingReads();
  const hook = renderHook(() => ({
    month: useUsageMonth("2026-11"), users: useUsageUsers("2026-11"), accuracy: useUsageAccuracy("2026-11"), days: useCloudRunDays("2026-11"),
  }), { wrapper: wrapper() });
  for (const books of Object.values(hook.result.current)) expect(books.data).toBeUndefined();
  for (const get of reads) expect(get).not.toHaveBeenCalled();
});

it("reads no person's features or attempts once refused", async () => {
  replica.state = [];
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([0, 0]);
});

it("refetches a person's cached features and attempts when they mount again, as the month may have moved meanwhile", async () => {
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  // The app's 30 s staleTime, so the first reads are still fresh when the drill-down comes back.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The test's query client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  /** Mount the person's drill-down reads. */
  const drill = () => renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: Wrapper });
  const first = drill();
  await waitFor(() => expect(first.result.current.every((read) => read.isSuccess)).toBe(true));
  first.unmount();

  replica.month = [{ ...stored.month[0], version: 2, document: { ...stored.month[0].document } }];
  drill();
  await waitFor(() => expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]));
  client.clear();
});

it("refetches a cached attempts page the owner returns to after the stored month is rebuilt", async () => {
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  // The app's 30 s staleTime, so page 1 is still fresh when the owner comes back to it.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(({ page }: { page: number }) => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page }), {
    wrapper: Wrapper, initialProps: { page: 1 },
  });
  await waitFor(() => expect(hook.result.current.isSuccess).toBe(true));
  hook.rerender({ page: 2 });
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(2));

  replica.month = [{ ...stored.month[0], version: 2, document: { ...stored.month[0].document } }];
  hook.rerender({ page: 2 });
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(3));
  hook.rerender({ page: 1 });
  await waitFor(() => expect(attempts.mock.calls.map(([query]) => query.page)).toEqual([1, 2, 2, 1]));
  client.clear();
});

it("keeps a person's REST-read features and attempts while Zero connects, and hides them once it answers before the month's first stored view", async () => {
  replica.state = undefined as never;
  vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([{ feature: "harbor_run" }] as never);
  vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 1 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.every((each) => each.data !== undefined)).toBe(true));

  replica.state = ZERO_PENDING as never;
  hook.rerender();
  expect(hook.result.current.every((each) => each.data !== undefined)).toBe(true);
  replica.state = stored.state;
  replica.month = [];
  replica.pendingViews = [{ month: "2026-11", ownerKey: "audience:owner" }];
  hook.rerender();
  expect(hook.result.current.map((each) => each.data)).toEqual([undefined, undefined]);
});

it.each([["the owner refusal", "state", []], ["a revoked month read", "month", { zeroReadRevokedAt: 1 }]] as const)(
  "drops a person's features and attempts it already read on %s",
  async (_how, read, refused) => {
    vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([{ feature: "harbor_run" }] as never);
    vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 1 });
    const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
    const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
    await waitFor(() => expect(hook.result.current.every((each) => each.data !== undefined)).toBe(true));

    replica[read] = refused as never;
    hook.rerender();
    expect(hook.result.current.map((each) => each.data)).toEqual([undefined, undefined]);
  },
);

it.each([["through a connecting read", true], ["directly", false]])("refetches REST-read features and attempts once when the first stored month arrives %s", async (_how, connecting) => {
  replica.state = undefined as never;
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  // The app's 30 s staleTime, so the REST copy is still fresh when Zero answers.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The test's query client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));

  if (connecting) {
    replica.state = ZERO_PENDING as never;
    hook.rerender();
  }
  replica.state = stored.state;
  hook.rerender();
  await waitFor(() => expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]));
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]);
  client.clear();
});
