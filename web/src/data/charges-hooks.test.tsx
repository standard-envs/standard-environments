import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useChargeRuns, useChargeTotals, useInFlightCharges } from "./charges-hooks";

const replica = vi.hoisted(() => ({ totals: undefined as unknown, runs: undefined as unknown, args: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroChargeTotals: () => replica.totals,
  useZeroChargeRuns: (args: unknown) => { replica.args = args; return replica.runs; },
  isZeroRevoked: (value: unknown) => !!value && typeof value === "object" && "zeroReadRevokedAt" in value,
}));

/** Supply a real query cache while mocking only the network and replica reads. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const total = { month: "2026-12", organizationId: "org", userId: "viewer", feature: "harbor_run", chargeCents: 17, inFlightCents: 0, runs: 51, running: 1 };
const run = { month: "2026-12", organizationId: "org", userId: "viewer", feature: "harbor_run", subjectKind: "job", subjectId: "run-1", launchedAt: Date.UTC(2026, 11, 9), chargeCents: 17, inFlightCents: 0, state: "running" };
afterEach(() => { client.clear(); vi.unstubAllGlobals(); replica.totals = undefined; replica.runs = undefined; });

it("waits for Zero and treats its empty answer as authoritative", () => {
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  replica.totals = ZERO_PENDING;
  const hook = renderHook(() => useChargeTotals("viewer", undefined), { wrapper });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(true);
  replica.totals = [];
  hook.rerender();
  expect(hook.result.current.data).toEqual([]);
  expect(fetch).not.toHaveBeenCalled();
});

it("uses the REST result when Zero is unavailable, then immediately replaces it with replicated totals", async () => {
  const fetch = vi.fn(async () => new Response(JSON.stringify({ totals: [{ month: "2026-12", organization_id: "org", user_id: "viewer", feature: "harbor_run", charge_cents: 17, runs: 51, running: 1 }] })));
  vi.stubGlobal("fetch", fetch);
  const hook = renderHook(() => useChargeTotals("viewer", undefined), { wrapper });
  await waitFor(() => expect(hook.result.current.data).toEqual([total]));
  replica.totals = [];
  hook.rerender();
  expect(hook.result.current.data).toEqual([]);
  replica.totals = { zeroReadRevokedAt: 1 };
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("takes the second page from the matching replica window and counts filtered runs from totals", () => {
  replica.runs = [...Array.from({ length: 50 }, (_, i) => ({ ...run, subjectId: `newer-${i}` })), run];
  const hook = renderHook(() => useChargeRuns("viewer", { month: "2026-12", feature: "harbor_run", page: 2 }, 51), { wrapper });
  expect(hook.result.current.data).toEqual({ runs: [run], page: 2, pageSize: 50, total: 51 });
  expect(replica.args).toEqual({ month: "2026-12", feature: "harbor_run", limit: 100 });
});

it("discards an old organization REST answer while reconnecting and when the next REST read refuses it", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ totals: [{ month: "2026-12", organization_id: "org", user_id: "viewer", feature: "harbor_run", charge_cents: 17, runs: 51, running: 1 }] })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "not found" }), { status: 404 }));
  vi.stubGlobal("fetch", fetch);
  const hook = renderHook(() => useChargeTotals("viewer", "org"), { wrapper });
  await waitFor(() => expect(hook.result.current.data).toEqual([total]));
  replica.totals = [];
  hook.rerender();
  expect(hook.result.current.data).toEqual([]);
  replica.totals = undefined;
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  await waitFor(() => expect(hook.result.current.error?.message).toBe("not found"));
  expect(hook.result.current.data).toBeUndefined();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("requests the selected organization, person, feature and page over REST", async () => {
  const fetch = vi.fn(async () => new Response(JSON.stringify({ runs: [{ month: "2026-12", organization_id: "org", user_id: "viewer", feature: "harbor_run", subject_kind: "job", subject_id: "run-1", launched_at: "2026-12-09T00:00:00Z", charge_cents: 17, state: "running" }], page: 2, page_size: 50, total: 51 })));
  vi.stubGlobal("fetch", fetch);
  const hook = renderHook(() => useChargeRuns("viewer", { month: "2026-12", organizationId: "org", userId: "viewer", feature: "harbor_run", page: 2 }, 0), { wrapper });
  await waitFor(() => expect(hook.result.current.data).toEqual({ runs: [run], page: 2, pageSize: 50, total: 51 }));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/charges/runs?month=2026-12&page=2&organization_id=org&user_id=viewer&feature=harbor_run"), expect.anything());
});

it("skips /charges/in-flight when running is zero and fetches only on transitions or manual refresh with no timers", async () => {
  const payload = {
    as_of: "2026-12-09T00:05:00Z",
    total_in_flight_cents: 12,
    by_feature_cents: { harbor_run: 12 },
    by_person_cents: { viewer: 12 },
    by_run: [{ month: "2026-12", organization_id: "org", user_id: "viewer", feature: "harbor_run", subject_kind: "job", subject_id: "run-1", in_flight_cents: 12 }],
  };
  const fetch = vi.fn(async () => new Response(JSON.stringify(payload)));
  vi.stubGlobal("fetch", fetch);

  const idle = renderHook(
    ({ running, key }: { running: number; key: string }) => useInFlightCharges("viewer", "org", "2026-12", running, key),
    { wrapper, initialProps: { running: 0, key: "1:17" } },
  );
  expect(idle.result.current.data).toBeUndefined();
  expect(fetch).not.toHaveBeenCalled();

  idle.rerender({ running: 1, key: "2:17" });
  await waitFor(() => expect(idle.result.current.data?.totalInFlightCents).toBe(12));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/charges/in-flight?month=2026-12&organization_id=org"), expect.anything());

  idle.rerender({ running: 1, key: "3:25" });
  expect(idle.result.current.data?.totalInFlightCents).toBe(12);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));

  await idle.result.current.refetch();
  expect(fetch).toHaveBeenCalledTimes(3);

  idle.rerender({ running: 0, key: "3:25" });
  expect(idle.result.current.data).toBeUndefined();
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("supersedes a pending initial fetch with no cached data when a transition arrives mid-flight", async () => {
  let resolveFirst!: (value: Response) => void;
  const first = new Promise<Response>((resolve) => { resolveFirst = resolve; });
  const fresh = {
    as_of: "2026-12-09T00:06:00Z",
    total_in_flight_cents: 12,
    by_feature_cents: { harbor_run: 12 },
    by_person_cents: { viewer: 12 },
    by_run: [],
  };
  const fetch = vi.fn()
    .mockImplementationOnce(() => first)
    .mockImplementationOnce(async () => new Response(JSON.stringify(fresh)));
  vi.stubGlobal("fetch", fetch);

  const hook = renderHook(
    ({ running, key }: { running: number; key: string }) => useInFlightCharges("viewer", "org", "2026-12", running, key),
    { wrapper, initialProps: { running: 2, key: "2:0" } },
  );
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));

  // Transition happens while the initial fetch is still pending and data is undefined.
  hook.rerender({ running: 1, key: "2:50" });
  resolveFirst(new Response(JSON.stringify({ ...fresh, total_in_flight_cents: 50 })));

  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(hook.result.current.data?.totalInFlightCents).toBe(12));
});
