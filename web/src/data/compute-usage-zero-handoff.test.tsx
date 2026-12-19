import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./compute-usage-client";
import { useCloudRunDays, useUsageAccuracy, useUsageAttempts, useUsageFeatures, useUsageMonth, useUsageMonths, useUsageUsers } from "./compute-usage-hooks";

const replica = vi.hoisted(() => ({ answer: undefined as unknown, view: [] as unknown[], attempts: [] as unknown[], markups: [] as unknown[] }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroComputeUsageIndex: () => replica.answer,
  // One answer for every read, unless a test gives the month view, markups or attempts read its own.
  useZeroComputeUsageMonth: () => replica.view.length > 0 ? replica.view[0] : replica.answer,
  useZeroComputeUsageMarkups: () => replica.markups.length > 0 ? replica.markups[0] : (Array.isArray(replica.answer) ? [] : replica.answer),
  useZeroComputeUsagePendingMonths: () => Array.isArray(replica.answer) ? [] : replica.answer,
  useZeroComputeUsagePendingViews: () => Array.isArray(replica.answer) ? [] : replica.answer,
  useZeroComputeUsageAttempts: () => replica.attempts.length > 0 ? replica.attempts[0] : (Array.isArray(replica.answer) ? [] : replica.answer),
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); replica.view = []; replica.attempts = []; replica.markups = []; });

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
it("uses REST when Zero is unavailable", async () => {
  replica.answer = undefined;
  const read = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue({ months: [], markup: null });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => useUsageMonths(), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.data).toEqual({ months: [], markup: null }));
  expect(read).toHaveBeenCalledOnce();
  hook.unmount();
  client.clear();
});

it("refreshes the REST cache when a previously live Zero read becomes unavailable", async () => {
  replica.answer = undefined;
  /** An ended, open month with no usage date. */
  const summary = (month: string) => ({ month, closed: false, ended: true, latestUsageDate: null });
  const old = { months: [summary("2026-09")], markup: null };
  const fresh = { months: [summary("2026-11")], markup: null };
  const read = vi.spyOn(api, "fetchUsageMonths").mockResolvedValueOnce(old).mockResolvedValue(fresh);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => useUsageMonths(), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.data?.months[0]?.month).toBe("2026-09"));
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  hook.rerender();
  expect(hook.result.current.data?.months[0]?.month).toBe("2026-11");
  replica.answer = undefined;
  hook.rerender();
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(hook.result.current.data?.months[0]?.month).toBe("2026-11"));
  hook.unmount();
  client.clear();
});

it("keeps REST's figures with no GET while Zero connects after REST answered, and drops them on a revocation", async () => {
  replica.answer = undefined;
  const months = { months: [{ month: "2026-09", closed: false, ended: true, latestUsageDate: null }], markup: null };
  const read = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue(months);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => useUsageMonths(), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.data).toEqual(months));

  replica.answer = ZERO_PENDING;
  hook.rerender();
  expect(hook.result.current).toMatchObject({ data: months, isLoading: false, isError: false });
  replica.answer = { zeroReadRevokedAt: 1 };
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(read).toHaveBeenCalledOnce();
  hook.unmount();
  client.clear();
});

it.each([ZERO_PENDING, { zeroReadRevokedAt: 1 }])("does not fall back when the owner read is pending or revoked", (answer) => {
  replica.answer = answer;
  /** A read that never answers. */
  const never = () => new Promise<never>(() => undefined);
  const reads = [
    vi.spyOn(api, "fetchUsageMonths").mockImplementation(never),
    vi.spyOn(api, "fetchUsageMonth").mockImplementation(never),
    vi.spyOn(api, "fetchUsageUsers").mockImplementation(never),
    vi.spyOn(api, "fetchUsageAccuracy").mockImplementation(never),
    vi.spyOn(api, "fetchCloudRunDays").mockImplementation(never),
  ];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => ({
    months: useUsageMonths(), month: useUsageMonth("2026-11"), users: useUsageUsers("2026-11"),
    accuracy: useUsageAccuracy("2026-11"), days: useCloudRunDays("2026-11"),
  }), { wrapper: Wrapper });
  for (const read of reads) expect(read).not.toHaveBeenCalled();
  expect(hook.result.current.months.data).toBeUndefined();
  hook.unmount();
  client.clear();
});

it("drops REST's figures with no GET once Zero answers while its first backfill is unfinished", async () => {
  replica.answer = undefined;
  const months = { months: [{ month: "2026-09", closed: false, ended: true, latestUsageDate: null }], markup: null };
  const read = vi.spyOn(api, "fetchUsageMonths").mockResolvedValue(months);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => useUsageMonths(), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.data).toEqual(months));

  replica.answer = [{ id: "months", ready: false, ownerKey: "audience:owner", monthIndex: [] }];
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  await waitFor(() => expect(hook.result.current).toMatchObject({ data: undefined, isLoading: true }));
  expect(read).toHaveBeenCalledOnce();
  hook.unmount();
  client.clear();
});

it.each([
  ["waits with no GET while it is pending", ZERO_PENDING, 0],
  ["falls back to its own GET while it is unavailable", undefined, 1],
  ["is refused with no GET once it is revoked", { zeroReadRevokedAt: 1 }, 0],
] as const)("serves the months from Zero while the month view, out of step, %s", (_how, view, gets) => {
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [view];
  /** A read that never answers. */
  const never = () => new Promise<never>(() => undefined);
  const months = vi.spyOn(api, "fetchUsageMonths").mockImplementation(never);
  const month = vi.spyOn(api, "fetchUsageMonth").mockImplementation(never);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => ({ months: useUsageMonths(), month: useUsageMonth("2026-11") }), { wrapper: Wrapper });
  expect(hook.result.current.months.data?.months.map((each) => each.month)).toEqual(["2026-11"]);
  expect(hook.result.current.month.data).toBeUndefined();
  expect([months.mock.calls.length, month.mock.calls.length]).toEqual([0, gets]);
  hook.unmount();
  client.clear();
});

it("re-reads open features and attempts from REST on a Zero-to-REST fallback so they agree with People", async () => {
  replica.answer = undefined;
  let version: "stale" | "fresh" = "stale";
  const baseTotals = {
    attempts: 1, estimate: { cents: 10, atMarkupCents: null, state: "value" as const },
    billed: { cents: 0, atMarkupCents: null, state: "value" as const },
    allocated: { cents: 0, atMarkupCents: null, state: "value" as const },
    running: 0, unpriced: 0, pendingExport: 0, unmatched: 0, gpuBilledCents: 0, gpuAllocatedCents: 0,
  };
  const usersRead = vi.spyOn(api, "fetchUsageUsers").mockImplementation(async () => [
    { ...baseTotals, userId: "alice", attempts: version === "stale" ? 1 : 2 },
  ]);
  const featuresRead = vi.spyOn(api, "fetchUsageFeatures").mockImplementation(async () => [
    { ...baseTotals, feature: version === "stale" ? "old_feature" : "fresh_feature", attempts: version === "stale" ? 1 : 2 },
  ]);
  const attemptsRead = vi.spyOn(api, "fetchUsageAttempts").mockImplementation(async () => ({
    attempts: [], page: 1, pageSize: 50, total: version === "stale" ? 1 : 2,
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** The test's query client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => ({
    users: useUsageUsers("2026-11"),
    features: useUsageFeatures("2026-11", "alice"),
    attempts: useUsageAttempts(query),
  }), { wrapper: Wrapper });
  await waitFor(() => expect([
    hook.result.current.users.data?.[0]?.attempts,
    hook.result.current.features.data?.[0]?.feature,
    hook.result.current.attempts.data?.total,
  ]).toEqual([1, "old_feature", 1]));

  const storedTotals = {
    attempts: 1, estimate_cents: 10, billed_cents: 0, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
  };
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [[{
    month: "2026-11", ownerKey: "audience:owner", document: {
      lines: {
        month: "2026-11", user_micros: 0, platform_micros: 0, always_on_micros: 0, unattributed_micros: 0,
        credits_micros: 0, carried_in_micros: 0, carried_in_months: [], rounding_residual_micros: 0,
        latest_usage_date: null, always_on_by_service: [],
      },
      totals: storedTotals, user_paid: storedTotals,
      users: [{ user_id: "alice", ...storedTotals }],
      user_features: { alice: [{ feature: "live_feature", ...storedTotals }] },
      accuracy: [], days: [], close: null,
    },
  }]];
  replica.attempts = [[{
    attemptId: "00000000-0000-4000-8000-000000000001", month: "2026-11", userId: "alice", feature: "live_feature",
    startedAtKey: "2026-11-10T10:00:00.000000Z", attemptKey: "a-1", hasEstimate: true, estimateCents: 10,
    hasBilled: false, billedCents: 0, outcome: "succeeded", ownerKey: "audience:owner",
    document: {
      attempt_id: "00000000-0000-4000-8000-000000000001", attempt_key: "a-1", feature: "live_feature",
      lane: "gcpbatch", phase: null, machine_type: null, source: "live", started_at: "2026-11-10T10:00:00Z",
      running_at: null, ended_at: null, outcome: "succeeded", reason: null, payer: null, payer_rule_version: null,
      approximations: [],
      estimate: { cents: 10, state: "value" },
      billed: { cents: null, state: "pending_export" },
      allocated: { cents: null, state: "pending_export" },
      parts: [],
    },
  }]];
  hook.rerender();

  version = "fresh";
  replica.answer = undefined;
  replica.view = [];
  replica.attempts = [];
  hook.rerender();
  await waitFor(() => expect(hook.result.current.users.data?.[0]?.attempts).toBe(2));
  await waitFor(() => expect([
    hook.result.current.features.data?.[0]?.feature,
    hook.result.current.attempts.data?.total,
  ]).toEqual(["fresh_feature", 2]));
  expect(usersRead).toHaveBeenCalledTimes(2);
  expect(featuresRead).toHaveBeenCalledTimes(2);
  expect(attemptsRead).toHaveBeenCalledTimes(2);
  hook.unmount();
  client.clear();
});

it("resets cached pre-Zero attempt pages for a user so returning to page 1 after fallback re-reads REST", async () => {
  replica.answer = undefined;
  let version: "stale" | "fresh" = "stale";
  const attemptsRead = vi.spyOn(api, "fetchUsageAttempts").mockImplementation(async ({ page }) => ({
    attempts: [], page, pageSize: 50, total: version === "stale" ? 60 : 75,
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(
    ({ page }: { page: number }) => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page }),
    { wrapper: Wrapper, initialProps: { page: 1 } },
  );
  await waitFor(() => expect(hook.result.current.data?.total).toBe(60));
  hook.rerender({ page: 2 });
  await waitFor(() => expect(attemptsRead).toHaveBeenCalledTimes(2));

  const totals = {
    attempts: 60, estimate_cents: 60, billed_cents: 0, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
  };
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [[{
    month: "2026-11", ownerKey: "audience:owner", document: {
      lines: {
        month: "2026-11", user_micros: 0, platform_micros: 0, always_on_micros: 0, unattributed_micros: 0,
        credits_micros: 0, carried_in_micros: 0, carried_in_months: [], rounding_residual_micros: 0,
        latest_usage_date: null, always_on_by_service: [],
      },
      totals, user_paid: totals,
      users: [{ user_id: "alice", ...totals }],
      user_features: { alice: [{ feature: "harbor_run", ...totals }] },
      accuracy: [], days: [], close: null,
    },
  }]];
  replica.attempts = [[]];
  hook.rerender({ page: 2 });

  version = "fresh";
  replica.answer = undefined;
  replica.view = [];
  replica.attempts = [];
  hook.rerender({ page: 1 });
  await waitFor(() => expect(hook.result.current.data?.total).toBe(75));
  expect(attemptsRead.mock.calls.map(([q]) => q.page)).toEqual([1, 2, 1]);
  hook.unmount();
  client.clear();
});

it.each([
  ["waits with no GET while it is pending", ZERO_PENDING, 0],
  ["falls back to its own GET while it is unavailable", undefined, 1],
  ["is refused with no GET once it is revoked", { zeroReadRevokedAt: 1 }, 0],
] as const)("serves features from Zero while the attempts read, out of step, %s", (_how, attemptsState, gets) => {
  const totals = {
    attempts: 1, estimate_cents: 10, billed_cents: 0, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
  };
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [[{
    month: "2026-11", ownerKey: "audience:owner", document: {
      lines: {
        month: "2026-11", user_micros: 0, platform_micros: 0, always_on_micros: 0, unattributed_micros: 0,
        credits_micros: 0, carried_in_micros: 0, carried_in_months: [], rounding_residual_micros: 0,
        latest_usage_date: null, always_on_by_service: [],
      },
      totals, user_paid: totals,
      users: [{ user_id: "alice", ...totals }],
      user_features: { alice: [{ feature: "harbor_run", ...totals }] },
      accuracy: [], days: [], close: null,
    },
  }]];
  replica.attempts = [attemptsState];
  /** A read that never answers. */
  const never = () => new Promise<never>(() => undefined);
  const features = vi.spyOn(api, "fetchUsageFeatures").mockImplementation(never);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockImplementation(never);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The test's query client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => ({
    features: useUsageFeatures("2026-11", "alice"),
    attempts: useUsageAttempts(query),
  }), { wrapper: Wrapper });
  expect(hook.result.current.features.data?.map((each) => each.feature)).toEqual(["harbor_run"]);
  expect(hook.result.current.attempts.data).toBeUndefined();
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([0, gets]);
  hook.unmount();
  client.clear();
});

/** Build one stored month view fixture with the given alice estimate cents. */
function makeMonthDoc(estimate: number) {
  const totals = {
    attempts: 1, estimate_cents: estimate, billed_cents: 0, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
  };
  return [{
    month: "2026-11", ownerKey: "audience:owner", document: {
      lines: {
        month: "2026-11", user_micros: 0, platform_micros: 0, always_on_micros: 0, unattributed_micros: 0,
        credits_micros: 0, carried_in_micros: 0, carried_in_months: [], rounding_residual_micros: 0,
        latest_usage_date: null, always_on_by_service: [],
      },
      totals, user_paid: totals,
      users: [{ user_id: "alice", ...totals }],
      user_features: { alice: [{ feature: "harbor_run", ...totals }] },
      accuracy: [], days: [], close: null,
    },
  }];
}

it("refetches an out-of-step REST attempts fallback when the live month document or active markup changes", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-02T12:00:00Z"));
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [makeMonthDoc(10)];
  replica.markups = [[{ markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" }]];
  replica.attempts = [undefined];
  const attempts = vi.spyOn(api, "fetchUsageAttempts")
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 1 })
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 2 })
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 3 })
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 4 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    { wrapper: Wrapper },
  );
  await waitFor(() => expect(hook.result.current.data?.total).toBe(1));
  expect(attempts).toHaveBeenCalledTimes(1);

  // Month document updates over Zero while attempts remains on REST fallback.
  replica.view = [makeMonthDoc(20)];
  hook.rerender();
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(hook.result.current.data?.total).toBe(2));

  // Markup-only change (new active markup) also refetches the out-of-step REST attempts page.
  replica.markups = [[
    { markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" },
    { markupId: "m2", multiplier: "2.0", effectiveFrom: "2026-11-01", ownerKey: "audience:owner" },
  ]];
  hook.rerender();
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(3));
  await waitFor(() => expect(hook.result.current.data?.total).toBe(3));

  // Reopening the REST-backed attempts page within staleTime always refetches on mount.
  hook.unmount();
  const reopened = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    { wrapper: Wrapper },
  );
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(4));
  await waitFor(() => expect(reopened.result.current.data?.total).toBe(4));
  reopened.unmount();
  client.clear();
});

it("refetches after an in-flight REST attempts response when the live Zero month moves mid-request", async () => {
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [makeMonthDoc(10)];
  replica.markups = [[{ markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" }]];
  replica.attempts = [undefined];
  let resolveFirst!: (value: api.UsageAttempts) => void;
  const first = new Promise<api.UsageAttempts>((resolve) => { resolveFirst = resolve; });
  const attempts = vi.spyOn(api, "fetchUsageAttempts")
    .mockReturnValueOnce(first)
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 9 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    { wrapper: Wrapper },
  );
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(1));

  // Month view moves while the first REST response is still in flight.
  replica.view = [makeMonthDoc(20)];
  hook.rerender();
  expect(attempts).toHaveBeenCalledTimes(1);

  resolveFirst({ attempts: [], page: 1, pageSize: 50, total: 1 });
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(hook.result.current.data?.total).toBe(9));
  hook.unmount();
  client.clear();
});

it("refetches cached REST attempts when books move during a pending Zero attempts read before fallback", async () => {
  replica.answer = [{ id: "months", ready: true, ownerKey: "audience:owner", monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: null }] }];
  replica.view = [makeMonthDoc(10)];
  replica.markups = [[{ markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" }]];
  replica.attempts = [undefined];
  const attempts = vi.spyOn(api, "fetchUsageAttempts")
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 1 })
    .mockResolvedValueOnce({ attempts: [], page: 1, pageSize: 50, total: 7 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  /** The test's query client around the hook. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const firstMount = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    { wrapper: Wrapper },
  );
  await waitFor(() => expect(firstMount.result.current.data?.total).toBe(1));
  firstMount.unmount();

  // Remount while Zero attempts is still pending (React Query mounts disabled), then books move before fallback.
  replica.attempts = [ZERO_PENDING];
  const secondMount = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    { wrapper: Wrapper },
  );
  replica.view = [makeMonthDoc(20)];
  secondMount.rerender();
  expect(attempts).toHaveBeenCalledTimes(1);

  // Zero attempts falls back to REST: must refetch instead of reusing stale cached total=1.
  replica.attempts = [undefined];
  secondMount.rerender();
  await waitFor(() => expect(attempts).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(secondMount.result.current.data?.total).toBe(7));
  secondMount.unmount();
  client.clear();
});
