import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./compute-usage-client";
import { useCloudRunDays, useUsageAccuracy, useUsageMonth, useUsageMonths, useUsageUsers } from "./compute-usage-hooks";

const replica = vi.hoisted(() => ({ answer: undefined as unknown, view: [] as unknown[] }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroComputeUsageIndex: () => replica.answer,
  // One answer for every read, unless a test gives the month view its own.
  useZeroComputeUsageMonth: () => replica.view.length > 0 ? replica.view[0] : replica.answer,
  useZeroComputeUsageMarkups: () => Array.isArray(replica.answer) ? [] : replica.answer,
  useZeroComputeUsagePendingMonths: () => Array.isArray(replica.answer) ? [] : replica.answer,
  useZeroComputeUsagePendingViews: () => Array.isArray(replica.answer) ? [] : replica.answer,
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));
afterEach(() => { cleanup(); vi.restoreAllMocks(); replica.view = []; });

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
