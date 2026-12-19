import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { ZeroComputeUsageAttemptsArgs } from "@/lib/zero-reads";
import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./compute-usage-client";
import { useCloudRunDays, useUsageAccuracy, useUsageAttempts, useUsageFeatures, useUsageMonth, useUsageMonths, useUsageUsers } from "./compute-usage-hooks";

const replica = vi.hoisted(() => {
  const totals = { attempts: 1, estimate_cents: 1, billed_cents: -1, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0 };
  const attempt = {
    attemptId: "00000000-0000-4000-8000-000000000011",
    ownerKey: "audience:owner",
    document: {
      attempt_id: "00000000-0000-4000-8000-000000000011",
      attempt_key: "run-1",
      feature: "harbor_run",
      lane: "gcpbatch",
      phase: "run",
      machine_type: "g2-standard-4",
      source: "live",
      started_at: "2026-11-16T10:00:00Z",
      running_at: null,
      ended_at: "2026-11-16T10:05:00Z",
      outcome: "succeeded",
      reason: null,
      payer: "user",
      payer_rule_version: "v1",
      approximations: [],
      estimate: { cents: 1, state: "value" as const },
      billed: { cents: -1, state: "value" as const },
      allocated: { cents: 0, state: "value" as const },
      parts: [{ part: "cpu", billed_cents: -1, allocated_cents: 0 }],
    },
  };
  return {
    pendingMonths: [] as { month: string; ownerKey: string }[],
    pendingViews: [] as { month: string | null; ownerKey: string }[],
    state: [{ id: "months", ready: true, monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: "2026-11-16" }], ownerKey: "audience:owner" }],
    markups: [{ markupId: "00000000-0000-4000-8000-000000000001", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" }],
    month: [{ month: "2026-11", listed: true, version: 2, ownerKey: "audience:owner", document: {
      lines: { month: "2026-11", user_micros: 1, platform_micros: 2, always_on_micros: 100,
        unattributed_micros: 0, credits_micros: 0, carried_in_micros: 0, carried_in_months: [],
        rounding_residual_micros: 0, latest_usage_date: "2026-11-16", always_on_by_service: [["Z service", 90], ["A service", 10]] },
      totals, user_paid: totals, users: [{ user_id: "alice", ...totals }],
      user_features: { alice: [{ feature: "harbor_run", ...totals }] } as Record<string, (typeof totals & { feature: string })[]> | undefined,
      accuracy: [{ lane: "gcpbatch", billed_per_run: true, billed_attempts: 1, estimate_for_billed_cents: 1,
        billed_cents: -1, allocated_attempts: 1, estimate_for_allocated_cents: 1, allocated_cents: 0 }],
      days: [{ day: "2026-11-10", pool_micros: 75, executions: 0, unpriced: 0, estimate_cents: 0 }], close: null,
    } }],
    attempts: [attempt] as unknown,
    lastAttemptCall: undefined as { args: ZeroComputeUsageAttemptsArgs | undefined; enabled: boolean } | undefined,
  };
});

vi.mock("@/lib/zero-reads", () => ({
  useZeroComputeUsageIndex: () => replica.state,
  useZeroComputeUsageMonth: (_month: string | null, enabled: boolean) => (enabled ? replica.month : undefined),
  useZeroComputeUsageMarkups: () => replica.markups,
  useZeroComputeUsagePendingMonths: (_month: string | null, enabled: boolean) => (enabled ? replica.pendingMonths : undefined),
  useZeroComputeUsagePendingViews: (_month: string | null, enabled: boolean) => (enabled ? replica.pendingViews : undefined),
  useZeroComputeUsageAttempts: (args: ZeroComputeUsageAttemptsArgs | undefined, enabled: boolean) => {
    replica.lastAttemptCall = { args, enabled };
    return enabled ? replica.attempts : undefined;
  },
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));

const stored = { state: replica.state, month: replica.month, markups: replica.markups, attempts: replica.attempts };
afterEach(() => {
  cleanup(); vi.useRealTimers(); vi.restoreAllMocks();
  replica.pendingMonths = []; replica.pendingViews = []; replica.state = stored.state; replica.month = stored.month;
  replica.markups = stored.markups; replica.attempts = stored.attempts; replica.lastAttemptCall = undefined;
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

/** Spies on the seven billing GETs, none of which answers. */
function billingReads() {
  /** A read that never answers. */
  const never = () => new Promise<never>(() => undefined);
  return [
    vi.spyOn(api, "fetchUsageMonths").mockImplementation(never),
    vi.spyOn(api, "fetchUsageMonth").mockImplementation(never),
    vi.spyOn(api, "fetchUsageUsers").mockImplementation(never),
    vi.spyOn(api, "fetchUsageAccuracy").mockImplementation(never),
    vi.spyOn(api, "fetchCloudRunDays").mockImplementation(never),
    vi.spyOn(api, "fetchUsageFeatures").mockImplementation(never),
    vi.spyOn(api, "fetchUsageAttempts").mockImplementation(never),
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
  expect(hook.result.current.month.data).toMatchObject({ month: "2026-12", totals: { attempts: 0, chargedCents: 0 }, close: null });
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

it("serves a person's features and attempts from Zero with no billing GETs and exact half-up prices", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-02T12:00:00Z"));
  const reads = billingReads();
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => ({
    features: useUsageFeatures("2026-11", "alice"),
    attempts: useUsageAttempts(query),
  }), { wrapper: wrapper() });
  expect(hook.result.current.features.data).toMatchObject([
    { feature: "harbor_run", estimate: { cents: 1, atMarkupCents: 2 }, billed: { cents: -1, atMarkupCents: -2 } },
  ]);
  expect(hook.result.current.attempts.data).toMatchObject({
    page: 1,
    pageSize: 50,
    total: 1,
    attempts: [{ attemptKey: "run-1", estimate: { cents: 1, atMarkupCents: 2 }, billed: { cents: -1, atMarkupCents: -2 } }],
  });
  expect(replica.lastAttemptCall).toEqual({
    args: { month: "2026-11", userId: "alice", sort: "started", limit: 1 },
    enabled: true,
  });
  await settle(() => [hook.result.current.features, hook.result.current.attempts]);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("updates features and attempts live with no GET when stored rows or the active markup change", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-02T12:00:00Z"));
  const reads = billingReads();
  const query = { month: "2026-11", userId: "alice", feature: "harbor_run", sort: "estimate" as const, page: 1 };
  const hook = renderHook(() => ({
    features: useUsageFeatures("2026-11", "alice"),
    attempts: useUsageAttempts(query),
  }), { wrapper: wrapper() });
  expect(hook.result.current.features.data?.[0]?.estimate.atMarkupCents).toBe(2);
  expect(hook.result.current.attempts.data?.attempts[0]?.estimate.atMarkupCents).toBe(2);
  expect(replica.lastAttemptCall?.args).toEqual({
    month: "2026-11", userId: "alice", feature: "harbor_run", sort: "estimate", limit: 1,
  });

  // A future markup does not change today's prices; a current markup updates both immediately.
  const future = { markupId: "00000000-0000-4000-8000-000000000003", multiplier: "5", effectiveFrom: "2999-01-01", ownerKey: "audience:owner" };
  replica.markups = [...stored.markups, future];
  hook.rerender();
  expect(hook.result.current.features.data?.[0]?.estimate.atMarkupCents).toBe(2);
  expect(hook.result.current.attempts.data?.attempts[0]?.estimate.atMarkupCents).toBe(2);

  const current = { markupId: "00000000-0000-4000-8000-000000000002", multiplier: "3", effectiveFrom: "2026-11-01", ownerKey: "audience:owner" };
  replica.markups = [...stored.markups, current, future];
  hook.rerender();
  expect(hook.result.current.features.data?.[0]?.estimate.atMarkupCents).toBe(3);
  expect(hook.result.current.attempts.data?.attempts[0]?.estimate.atMarkupCents).toBe(3);
  await settle(() => [hook.result.current.features, hook.result.current.attempts]);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("waits with no GET for a deep-linked month or a v1 month document lacking user_features, then serves v2", async () => {
  const reads = billingReads();
  replica.month = [{ ...stored.month[0], version: 1, document: { ...stored.month[0].document, user_features: undefined } }];
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)] as const, { wrapper: wrapper() });
  expect(hook.result.current[0]).toMatchObject({ data: undefined, isLoading: true });
  expect(hook.result.current[1]).toMatchObject({ data: undefined, isLoading: true });
  expect(replica.lastAttemptCall?.enabled).toBe(false);

  replica.month = [];
  replica.pendingViews = [{ month: "2026-11", ownerKey: "audience:owner" }];
  hook.rerender();
  expect(hook.result.current[0]).toMatchObject({ data: undefined, isLoading: true });
  expect(hook.result.current[1]).toMatchObject({ data: undefined, isLoading: true });

  replica.month = stored.month;
  replica.pendingViews = [];
  hook.rerender();
  expect(hook.result.current[0].data?.map((each) => each.feature)).toEqual(["harbor_run"]);
  expect(hook.result.current[1].data?.total).toBe(1);
  await settle(() => hook.result.current);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("prices nothing and leaves the gap empty on stored books with no markup row", () => {
  replica.markups = [];
  const reads = billingReads();
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => ({
    months: useUsageMonths(), month: useUsageMonth("2026-11"), users: useUsageUsers("2026-11"),
    features: useUsageFeatures("2026-11", "alice"), attempts: useUsageAttempts(query),
  }), { wrapper: wrapper() });
  expect(hook.result.current.months.data?.markup).toBeNull();
  expect(hook.result.current.month.data?.totals.estimate).toMatchObject({ cents: 1, atMarkupCents: null });
  expect(hook.result.current.month.data?.gap).toEqual({ estimate: null, billed: null, allocated: null });
  expect(hook.result.current.users.data).toMatchObject([{ userId: "alice", estimate: { cents: 1, atMarkupCents: null } }]);
  expect(hook.result.current.features.data).toMatchObject([{ feature: "harbor_run", estimate: { cents: 1, atMarkupCents: null } }]);
  expect(hook.result.current.attempts.data?.attempts[0]?.estimate).toMatchObject({ cents: 1, atMarkupCents: null });
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("skips the attempts Zero subscription with no GET when total is 0 or the requested page is past total", async () => {
  const reads = billingReads();
  const pastPage = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 2 }),
    { wrapper: wrapper() },
  );
  expect(pastPage.result.current.data).toEqual({ attempts: [], page: 2, pageSize: 50, total: 1 });
  expect(replica.lastAttemptCall?.enabled).toBe(false);

  replica.month = [];
  const empty = renderHook(
    () => [
      useUsageFeatures("2026-11", "alice"),
      useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    ] as const,
    { wrapper: wrapper() },
  );
  expect(empty.result.current[0].data).toEqual([]);
  expect(empty.result.current[1].data).toEqual({ attempts: [], page: 1, pageSize: 50, total: 0 });
  expect(replica.lastAttemptCall?.enabled).toBe(false);
  await settle(() => [pastPage.result.current, ...empty.result.current]);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("falls back to REST for invalid drill-down arguments so the page shows REST's error", async () => {
  const features = vi.spyOn(api, "fetchUsageFeatures").mockRejectedValue(new Error("422: bad month"));
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockRejectedValue(new Error("422: page >= 1"));
  const hook = renderHook(() => ({
    badMonth: useUsageFeatures("2026-9", "alice"),
    badPage: useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 0 }),
  }), { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.badMonth.error?.message).toBe("422: bad month"));
  await waitFor(() => expect(hook.result.current.badPage.error?.message).toBe("422: page >= 1"));
  expect(features).toHaveBeenCalledOnce();
  expect(attempts).toHaveBeenCalledOnce();
});

it.each(["month", "markups", "pendingMonths", "pendingViews"] as const)("refuses a month's books when only its %s read is revoked, with no GET and no figures", (read) => {
  replica[read] = { zeroReadRevokedAt: 1 } as never;
  const reads = billingReads();
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => ({
    month: useUsageMonth("2026-11"), users: useUsageUsers("2026-11"), accuracy: useUsageAccuracy("2026-11"),
    days: useCloudRunDays("2026-11"), features: useUsageFeatures("2026-11", "alice"), attempts: useUsageAttempts(query),
  }), { wrapper: wrapper() });
  for (const books of Object.values(hook.result.current)) expect(books.data).toBeUndefined();
  for (const get of reads) expect(get).not.toHaveBeenCalled();
});

it("reads no person's features or attempts once refused", async () => {
  replica.state = [];
  const reads = billingReads();
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  expect(hook.result.current.map((each) => each.data)).toEqual([undefined, undefined]);
  await settle(() => hook.result.current);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("does not flash the previous person's rows while a newly selected person's attempts load from Zero", () => {
  const reads = billingReads();
  const totals = stored.month[0].document.totals;
  replica.month = [{
    ...stored.month[0],
    document: {
      ...stored.month[0].document,
      users: [{ user_id: "alice", ...totals }, { user_id: "bob", ...totals }],
      user_features: { alice: [{ feature: "harbor_run", ...totals }], bob: [{ feature: "trial_eval", ...totals }] },
    },
  }];
  const hook = renderHook(
    ({ userId }: { userId: string }) => useUsageAttempts({ month: "2026-11", userId, feature: null, sort: "started", page: 1 }),
    { wrapper: wrapper(), initialProps: { userId: "alice" } },
  );
  expect(hook.result.current.data?.attempts[0]?.attemptKey).toBe("run-1");

  replica.attempts = ZERO_PENDING;
  hook.rerender({ userId: "bob" });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(true);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
});

it("keeps the previous page visible while sorting or paging the same user-month scope over Zero", () => {
  const reads = billingReads();
  const hook = renderHook(
    ({ sort }: { sort: api.AttemptSort }) => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort, page: 1 }),
    { wrapper: wrapper(), initialProps: { sort: "started" as api.AttemptSort } },
  );
  expect(hook.result.current.data?.attempts[0]?.attemptKey).toBe("run-1");

  replica.attempts = ZERO_PENDING;
  hook.rerender({ sort: "estimate" });
  expect(hook.result.current.data?.attempts[0]?.attemptKey).toBe("run-1");
  expect(hook.result.current.isLoading).toBe(false);
  for (const read of reads) expect(read).not.toHaveBeenCalled();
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

it.each([
  ["the owner refusal", "state", []],
  ["a revoked month read", "month", { zeroReadRevokedAt: 1 }],
  ["a revoked attempts read", "attempts", { zeroReadRevokedAt: 1 }],
] as const)("drops a person's features and attempts on %s with no extra GET", async (_how, read, refused) => {
  const reads = billingReads();
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)], { wrapper: wrapper() });
  expect(hook.result.current.every((each) => each.data !== undefined)).toBe(true);

  replica[read] = refused as never;
  hook.rerender();
  if (read === "attempts") {
    expect(hook.result.current[0].data).toBeDefined();
    expect(hook.result.current[1].data).toBeUndefined();
  } else {
    expect(hook.result.current.map((each) => each.data)).toEqual([undefined, undefined]);
  }
  await settle(() => hook.result.current);
  for (const get of reads) expect(get).not.toHaveBeenCalled();
});

it.each([["through a connecting read", true], ["directly", false]])("switches REST-read features and attempts onto Zero with no extra GET when the first stored month arrives %s", async (_how, connecting) => {
  replica.state = undefined as never;
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([]);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 0 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The test's query client around the hooks. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)] as const, { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.every((read) => read.isSuccess)).toBe(true));

  if (connecting) {
    replica.state = ZERO_PENDING as never;
    hook.rerender();
  }
  replica.state = stored.state;
  hook.rerender();
  expect(hook.result.current[0].data?.map((each) => each.feature)).toEqual(["harbor_run"]);
  expect(hook.result.current[1].data?.total).toBe(1);
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);
  client.clear();
});

it("drops cached REST rows on a Zero refusal so a later pending state stays empty", async () => {
  replica.state = undefined as never;
  const read = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([{ feature: "harbor_run" }] as never);
  const hook = renderHook(() => useUsageFeatures("2026-11", "alice"), { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.data).toEqual([{ feature: "harbor_run" }]));

  replica.state = [];
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();

  replica.state = ZERO_PENDING as never;
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  await settle(() => [hook.result.current]);
  expect(read).toHaveBeenCalledOnce();
});

it("drops unmounted compute-usage REST keys on a Zero refusal so switching back while pending stays empty", async () => {
  replica.state = undefined as never;
  vi.spyOn(api, "fetchUsageFeatures").mockImplementation(async (_month, userId) => [{ feature: `${userId}_run` }] as never);
  const hook = renderHook(({ userId }: { userId: string }) => useUsageFeatures("2026-11", userId), {
    wrapper: wrapper(),
    initialProps: { userId: "alice" },
  });
  await waitFor(() => expect(hook.result.current.data).toEqual([{ feature: "alice_run" }]));

  hook.rerender({ userId: "bob" });
  await waitFor(() => expect(hook.result.current.data).toEqual([{ feature: "bob_run" }]));

  replica.state = [];
  hook.rerender({ userId: "bob" });
  expect(hook.result.current.data).toBeUndefined();

  replica.state = ZERO_PENDING as never;
  hook.rerender({ userId: "bob" });
  expect(hook.result.current.data).toBeUndefined();

  hook.rerender({ userId: "alice" });
  expect(hook.result.current.data).toBeUndefined();
  await settle(() => [hook.result.current]);
});

it("resets mounted REST features and attempts queries on a Zero refusal without starting a new GET", async () => {
  replica.state = undefined as never;
  const features = vi.spyOn(api, "fetchUsageFeatures").mockResolvedValue([{ feature: "harbor_run" }] as never);
  const attempts = vi.spyOn(api, "fetchUsageAttempts").mockResolvedValue({ attempts: [], page: 1, pageSize: 50, total: 1 });
  const query = { month: "2026-11", userId: "alice", feature: null, sort: "started" as const, page: 1 };
  const hook = renderHook(() => [useUsageFeatures("2026-11", "alice"), useUsageAttempts(query)] as const, { wrapper: wrapper() });
  await waitFor(() => expect(hook.result.current.every((read) => read.data !== undefined)).toBe(true));

  replica.state = [];
  hook.rerender();
  expect(hook.result.current.map((read) => read.data)).toEqual([undefined, undefined]);

  replica.state = ZERO_PENDING as never;
  hook.rerender();
  expect(hook.result.current.map((read) => read.data)).toEqual([undefined, undefined]);
  await settle(() => hook.result.current);
  expect([features.mock.calls.length, attempts.mock.calls.length]).toEqual([1, 1]);
});
