import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "./compute-usage-client";
import { useCloudRunDays, useUsageAccuracy, useUsageMonth, useUsageMonths, useUsageUsers } from "./compute-usage-hooks";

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
  useZeroComputeUsageMonth: () => replica.month,
  useZeroComputeUsageMarkups: () => replica.markups,
  useZeroComputeUsagePendingMonths: () => replica.pendingMonths,
  useZeroComputeUsagePendingViews: () => replica.pendingViews,
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); replica.pendingMonths = []; replica.pendingViews = []; });

it("uses stored month views without billing GETs and keeps exact half-up prices", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-02T12:00:00Z"));
  const never = () => new Promise<never>(() => undefined);
  const reads = [
    vi.spyOn(api, "fetchUsageMonths").mockImplementation(never),
    vi.spyOn(api, "fetchUsageMonth").mockImplementation(never),
    vi.spyOn(api, "fetchUsageUsers").mockImplementation(never),
    vi.spyOn(api, "fetchUsageAccuracy").mockImplementation(never),
    vi.spyOn(api, "fetchCloudRunDays").mockImplementation(never),
  ];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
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
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => useUsageMonth("2026-11"), { wrapper: Wrapper });
  expect(hook.result.current.data?.totals.estimate.cents).toBe(1);
  expect(hook.result.current.isLoading).toBe(false);
  expect(read).not.toHaveBeenCalled();
  hook.unmount();
  client.clear();
});
