import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";

import * as api from "./compute-usage-client";
import type { UsageMonth, UsageMonths } from "./compute-usage-client";
import { computeUsageKeys, useCloudRunDays, useUsageAccuracy, useUsageAttempts, useUsageFeatures, useUsageMonth, useUsageMonths } from "./compute-usage-hooks";
import { UsageClockProvider } from "./usage-clock";

const replica = vi.hoisted(/** Build the fake replica rows. */ () => {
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

vi.mock("@/lib/zero-reads", /** Answer the five Zero reads from the fake replica. */ () => ({
  useZeroComputeUsageIndex: () => replica.state,
  useZeroComputeUsageMonth: (_month: string | null, enabled: boolean) => (enabled ? replica.month : undefined),
  useZeroComputeUsageAttempts: () => undefined,
  useZeroComputeUsageMarkups: () => replica.markups,
  useZeroComputeUsagePendingMonths: (_month: string | null, enabled: boolean) => (enabled ? replica.pendingMonths : undefined),
  useZeroComputeUsagePendingViews: (_month: string | null, enabled: boolean) => (enabled ? replica.pendingViews : undefined),
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));

const stored = { state: replica.state, month: replica.month, markups: replica.markups };

afterEach(/** Restore the fixture, timers and spies. */ () => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  replica.pendingMonths = [];
  replica.pendingViews = [];
  replica.state = stored.state;
  replica.month = stored.month;
  replica.markups = stored.markups;
});

/** A fresh query client around the hooks. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The client's provider around the hooks. */
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

it("prices and ends the first Zero render after a boundary crossed while it was pending", /** The clock must be current on the resume render, not one timer tick later. */ () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-31T23:00:00Z"));
  replica.state = ZERO_PENDING as never;
  replica.markups = ZERO_PENDING as never;
  replica.month = ZERO_PENDING as never;
  const hook = renderHook(/** Mount the usage hooks. */ () => ({ months: useUsageMonths(), month: useUsageMonth("2026-11") }), { wrapper: wrapper() });

  act(/** Cross the bill boundary while the Zero reads wait. */ () => vi.advanceTimersByTime(9 * 60 * 60 * 1000 + 1000));
  replica.state = [{ ...stored.state[0], monthIndex: [{ month: "2026-12", closed: false, latest_usage_date: "2026-12-01" }] }];
  replica.month = stored.month;
  replica.markups = [...stored.markups, { markupId: "00000000-0000-4000-8000-000000000004", multiplier: "2", effectiveFrom: "2027-01-01", ownerKey: "audience:owner" }];
  hook.rerender();

  expect(hook.result.current.months.data?.months).toMatchObject([{ month: "2026-12", ended: true }]);
  expect(hook.result.current.month.data?.markup?.multiplier).toBe("2");
});

it("refetches REST books only when the bill-day boundary is reached", /** A REST-backed open page must cross midnight without a refetch on a plain render. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-30T12:00:00Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  replica.month = undefined as never;
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const accuracy = vi.spyOn(api, "fetchUsageAccuracy").mockResolvedValue([]);
  const days = vi.spyOn(api, "fetchCloudRunDays").mockResolvedValue([]);
  const hook = renderHook(/** Mount the usage hooks. */ () => ({ months: useUsageMonths(), accuracy: useUsageAccuracy("2026-11"), days: useCloudRunDays("2026-11") }), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect([months.mock.calls.length, accuracy.mock.calls.length, days.mock.calls.length]).toEqual([1, 1, 1]);
  hook.rerender();
  await act(/** Flush the pending work. */ async () => undefined);
  expect([months.mock.calls.length, accuracy.mock.calls.length, days.mock.calls.length]).toEqual([1, 1, 1]);

  act(/** Cross the bill-day boundary. */ () => vi.advanceTimersByTime(20 * 60 * 60 * 1000 + 1000));

  await act(/** Flush the pending work. */ async () => undefined);
  expect([months.mock.calls.length, accuracy.mock.calls.length, days.mock.calls.length]).toEqual([2, 2, 2]);
});

it("refetches REST books when a known markup starts", /** Zero's markup list still bounds a page whose books are on REST. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-14T07:00:00Z"));
  replica.state = undefined as never;
  replica.month = undefined as never;
  replica.markups = [...stored.markups, { markupId: "00000000-0000-4000-8000-000000000005", multiplier: "2", effectiveFrom: "2026-11-14", ownerKey: "audience:owner" }];
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);

  act(/** Cross the known markup start at Pacific midnight. */ () => vi.advanceTimersByTime(60 * 60 * 1000 + 1000));

  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(2);
});

it("keeps a crossing until REST can use it", /** A boundary crossed while pending must not be consumed before a fallback. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const hook = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);

  replica.state = ZERO_PENDING as never;
  replica.markups = ZERO_PENDING as never;
  hook.rerender();
  await act(/** Flush the pending work. */ async () => undefined);
  act(/** Cross the bill boundary while Zero is pending. */ () => vi.advanceTimersByTime(11_000));

  replica.state = undefined as never;
  replica.markups = undefined as never;
  hook.rerender();
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(2);
});

it("refetches a fresh REST cache on mount after a boundary", /** A page reopened just after a boundary must not reuse pre-boundary figures. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The retained query client around the hooks, across the unmount. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const first = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);
  first.unmount();

  vi.setSystemTime(new Date("2026-12-01T08:00:01Z"));
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(2);
});


it("uses newly arrived markup rows on the render that receives them", /** Rows answered after their start must not leave one stale render. */ () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-14T07:59:50Z"));
  replica.state = ZERO_PENDING as never;
  replica.markups = ZERO_PENDING as never;
  replica.month = ZERO_PENDING as never;
  const hook = renderHook(/** Mount the usage hooks. */ () => useUsageMonth("2026-11"), { wrapper: wrapper() });

  vi.setSystemTime(new Date("2026-11-14T08:00:01Z"));
  replica.state = stored.state;
  replica.month = stored.month;
  replica.markups = [...stored.markups, { markupId: "00000000-0000-4000-8000-000000000006", multiplier: "2", effectiveFrom: "2026-11-14", ownerKey: "audience:owner" }];
  hook.rerender();

  expect(hook.result.current.data?.markup?.multiplier).toBe("2");
});

it("refetches a REST drill-down when a known markup starts", /** People and the open person must cross the markup boundary together. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-14T07:00:00Z"));
  replica.state = undefined as never;
  replica.month = undefined as never;
  replica.markups = [...stored.markups, { markupId: "00000000-0000-4000-8000-000000000007", multiplier: "2", effectiveFrom: "2026-11-14", ownerKey: "audience:owner" }];
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  renderHook(/** Mount the usage hooks. */ () => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);

  act(/** Cross the known markup start at Pacific midnight. */ () => vi.advanceTimersByTime(60 * 60 * 1000 + 1000));

  await act(/** Flush the pending work. */ async () => undefined);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([2, 2]);
});

it("refetches a fresh REST cache on mount after a known markup starts", /** A reopened page must not keep pre-markup REST figures. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-14T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = [...stored.markups, { markupId: "00000000-0000-4000-8000-000000000008", multiplier: "2", effectiveFrom: "2026-11-14", ownerKey: "audience:owner" }];
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The retained query client around the hooks, across the unmount. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const first = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);
  first.unmount();

  vi.setSystemTime(new Date("2026-11-14T08:00:01Z"));
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(2);
});


it("queues a REST read when a boundary crosses an in-flight GET", /** A response from before the boundary must not stand as the new period's answer. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the old request's answer. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementationOnce(/** Hold the first read open. */ () => held).mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);

  act(/** Cross the bill boundary while the first GET is still running. */ () => vi.advanceTimersByTime(11_000));
  await act(/** Settle the held read. */ async () => { answer({ months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }], markup: null }); });

  expect(months).toHaveBeenCalledTimes(2);
});


it("refreshes every page section from the shared clock at a bill boundary", /** The provider, not a hook-local clock, must drive the page. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-30T12:00:00Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  replica.month = undefined as never;
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const accuracy = vi.spyOn(api, "fetchUsageAccuracy").mockResolvedValue([]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const timeouts = vi.spyOn(globalThis, "setTimeout");
  /** The page's shared clock around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}><UsageClockProvider>{children}</UsageClockProvider></QueryClientProvider>;
  }
  renderHook(/** Mount the usage hooks. */ () => ({ months: useUsageMonths(), accuracy: useUsageAccuracy("2026-11") }), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);
  expect([months.mock.calls.length, accuracy.mock.calls.length]).toEqual([1, 1]);
  expect(timeouts.mock.calls.filter(([, delay]) => typeof delay === "number" && delay > 3_600_000)).toHaveLength(1);

  act(/** Cross the bill-day boundary. */ () => vi.advanceTimersByTime(20 * 60 * 60 * 1000 + 1000));

  await act(/** Flush the pending work. */ async () => undefined);
  expect([months.mock.calls.length, accuracy.mock.calls.length]).toEqual([2, 2]);
});


it("rereads a GET that started before a bill boundary when markups re-answer", /** A fresh markup answer must not cancel the due boundary tick silently. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the old request's answer. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementationOnce(/** Hold the first read open. */ () => held).mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const hook = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);

  vi.setSystemTime(new Date("2026-12-01T08:00:01Z"));
  replica.markups = [];
  hook.rerender();
  act(/** Let the due boundary timer run. */ () => vi.advanceTimersByTime(10_000));
  await act(/** Settle the held read. */ async () => { answer({ months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }], markup: null }); });

  expect(months).toHaveBeenCalledTimes(2);
});


it("queues a reread for a query already fetching when the page mounts after a boundary", /** A pre-existing GET must not supply the first post-boundary answer. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T08:00:01Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the old request's answer. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  void client.fetchQuery({ queryKey: computeUsageKeys.months, queryFn: /** Start the pre-boundary read. */ () => held });
  /** The retained client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);

  await act(/** Settle the held read. */ async () => { answer({ months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }], markup: null }); });
  await act(/** Flush the pending work. */ async () => undefined);
  await act(/** Flush the pending work. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(1);
});


it("rereads a cache stamped exactly at the boundary", /** A result completed at the boundary is still from before it. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T08:00:00Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  const months = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  client.setQueryData(computeUsageKeys.months, { months: [], markup: null });
  /** The pre-seeded client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(1);
});

it("rereads after a boundary when the old GET rejects", /** A failed pre-boundary read must still be followed by a current one. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let fail!: (reason: Error) => void;
  const held = new Promise<UsageMonths>(/** Retain the old request's rejection. */ (_, reject) => { fail = reject; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementationOnce(/** Hold the first read open. */ () => held).mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);

  act(/** Cross the bill boundary while the first GET runs. */ () => vi.advanceTimersByTime(11_000));
  await act(/** Reject the held read. */ async () => { fail(new Error("old period failed")); });
  await act(/** Flush the pending work. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(2);
});

it("rereads when a pre-boundary response settles before the boundary effect runs", /** The timer crossing itself must make the old answer stale. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the old request's answer. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementationOnce(/** Hold the first read open. */ () => held).mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(1);

  act(/** Cross and settle the old GET in the same turn. */ () => {
    vi.advanceTimersByTime(11_000);
    answer({ months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }], markup: null });
  });
  await act(/** Flush the pending work. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(2);
});


it("rereads a settled REST response when late markup rows reveal its boundary", /** A response before the schedule was known cannot answer the new markup. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-11-14T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the old request's answer. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementationOnce(/** Hold the first read open. */ () => held).mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const hook = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);

  vi.setSystemTime(new Date("2026-11-14T08:00:02Z"));
  await act(/** Settle the held read. */ async () => { answer({ months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }], markup: null }); });
  vi.setSystemTime(new Date("2026-11-14T08:00:02Z"));
  replica.markups = [...stored.markups, { markupId: "00000000-0000-4000-8000-000000000009", multiplier: "2", effectiveFrom: "2026-11-14", ownerKey: "audience:owner" }];
  hook.rerender();
  await act(/** Flush the reread. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(2);
});


it("keeps an unchanged markup answer from cancelling a due boundary timer", /** A same-schedule re-answer must not erase the crossing. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = stored.markups;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the pre-boundary read. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementationOnce(/** Hold the first read open. */ () => held).mockResolvedValue({
    months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }],
    markup: null,
  });
  const hook = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: wrapper() });
  await act(/** Flush the pending work. */ async () => undefined);

  vi.setSystemTime(new Date("2026-12-01T08:00:00.500Z"));
  await act(/** Settle the held read after the boundary. */ async () => { answer({ months: [{ month: "2026-11", closed: false, ended: false, latestUsageDate: "2026-11-16" }], markup: null }); });
  replica.markups = [...stored.markups];
  hook.rerender();
  await act(/** Flush the unchanged-schedule render. */ async () => undefined);
  act(/** Let the due timer run. */ () => vi.advanceTimersByTime(10_000));
  await act(/** Flush the reread. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(2);
  hook.unmount();
});

it("resets the in-flight flag when the query key changes", /** A new key already fetching must still queue its post-boundary read. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonth) => void;
  const held = new Promise<UsageMonth>(/** Retain the pre-boundary read. */ (resolve) => { answer = resolve; });
  const month = vi.spyOn(api, "fetchUsageMonth").mockResolvedValue({} as UsageMonth);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The retained client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  void client.prefetchQuery({ queryKey: computeUsageKeys.month("2026-12"), queryFn: /** Start the pre-boundary read. */ () => held });
  const hook = renderHook(/** Mount the usage hooks. */ ({ month: selected }) => useUsageMonth(selected), { wrapper: Wrapper, initialProps: { month: "2026-11" } });
  await act(/** Flush the pending work. */ async () => undefined);

  vi.setSystemTime(new Date("2026-12-01T08:00:01Z"));
  hook.rerender({ month: "2026-12" });
  await act(/** Settle the old key's read. */ async () => { answer({} as UsageMonth); });
  await act(/** Flush the reread. */ async () => undefined);

  expect(month.mock.calls.filter(([selected]) => selected === "2026-12")).toHaveLength(1);
});


it("queues one reread when two events meet one in-flight GET", /** Two follow-ups on the same promise would cancel and restart the first read. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  let answer!: (value: UsageMonths) => void;
  const held = new Promise<UsageMonths>(/** Retain the refetch. */ (resolve) => { answer = resolve; });
  const months = vi.spyOn(api, "fetchUsageMonths")
    .mockResolvedValueOnce({ months: [], markup: null })
    .mockImplementationOnce(/** Hold the refetch open. */ () => held)
    .mockResolvedValue({ months: [], markup: null });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The retained client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Mount the usage hooks. */ () => useUsageMonths(), { wrapper: Wrapper });
  await act(/** Flush the pending work. */ async () => undefined);
  void client.refetchQueries({ queryKey: computeUsageKeys.months });
  await act(/** Flush the held refetch start. */ async () => undefined);
  expect(months).toHaveBeenCalledTimes(2);

  act(/** Cross the bill boundary. */ () => vi.advanceTimersByTime(10_000));
  vi.setSystemTime(new Date("2026-12-01T08:00:01Z"));
  replica.markups = stored.markups;
  hook.rerender();
  await act(/** Flush the schedule change. */ async () => undefined);
  await act(/** Settle the held refetch. */ async () => { answer({ months: [], markup: null }); });
  await act(/** Flush the single follow-up. */ async () => undefined);

  expect(months).toHaveBeenCalledTimes(3);
  hook.unmount();
});


it("does not carry a previous key's fetch start onto a new query", /** A fresh key cache after the schedule is known must not be invalidated by the old start. */ async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-01T07:59:50Z"));
  replica.state = undefined as never;
  replica.markups = undefined as never;
  replica.month = undefined as never;
  const held = new Promise<UsageMonth>(/** Hold the first key's read. */ () => undefined);
  const month = vi.spyOn(api, "fetchUsageMonth").mockImplementationOnce(/** Hold the first key's read. */ () => held).mockResolvedValue({} as UsageMonth);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The retained client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Mount the usage hooks. */ ({ month: selected }) => useUsageMonth(selected), { wrapper: Wrapper, initialProps: { month: "2026-11" } });
  await act(/** Flush the pending work. */ async () => undefined);

  vi.setSystemTime(new Date("2026-12-01T08:00:00Z"));
  replica.markups = stored.markups;
  hook.rerender({ month: "2026-11" });
  await act(/** Establish the known schedule. */ async () => undefined);

  vi.setSystemTime(new Date("2026-12-01T08:00:01Z"));
  client.setQueryData(computeUsageKeys.month("2026-12"), {} as UsageMonth);
  vi.setSystemTime(new Date("2026-12-01T08:00:02Z"));
  hook.rerender({ month: "2026-12" });
  await act(/** Flush the key change. */ async () => undefined);

  expect(month.mock.calls.filter(([selected]) => selected === "2026-12")).toHaveLength(0);
});
