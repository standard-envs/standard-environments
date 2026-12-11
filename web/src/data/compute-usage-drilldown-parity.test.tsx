import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { ZeroComputeUsageAttemptsArgs } from "@/lib/zero-reads";
import * as api from "./compute-usage-client";
import { useUsageAttempts, useUsageFeatures } from "./compute-usage-hooks";
import {
  emptyUsageMonth,
  type StoredAttemptDocument,
  type StoredUsageMonth,
} from "./compute-usage-stored";

interface StoredRow {
  readonly attemptId: string;
  readonly document: StoredAttemptDocument;
}

/** Build one stored attempt row matching `attempt_view_rows` in Python. */
function makeRow(index: number, overrides: Partial<StoredAttemptDocument> = {}): StoredRow {
  const id = `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`;
  const minute = String(Math.floor(index / 60)).padStart(2, "0");
  const second = String(index % 60).padStart(2, "0");
  const startedAt = overrides.started_at ?? `2026-11-10T10:${minute}:${second}Z`;
  const document: StoredAttemptDocument = {
    attempt_id: id,
    attempt_key: overrides.attempt_key ?? `run-${String(index).padStart(3, "0")}`,
    feature: overrides.feature ?? (index % 2 === 0 ? "harbor_run" : "trial_eval"),
    lane: "gcpbatch",
    phase: "run",
    machine_type: "g2-standard-4",
    source: "live",
    started_at: startedAt,
    running_at: null,
    ended_at: "2026-11-10T12:00:00Z",
    outcome: "succeeded",
    reason: null,
    payer: "user",
    payer_rule_version: "v1",
    approximations: [],
    estimate: { cents: 10, state: "value" },
    billed: { cents: 4, state: "value" },
    allocated: { cents: 4, state: "value" },
    parts: [{ part: "gpu:nvidia-l4", billed_cents: 4, allocated_cents: 4 }],
    ...overrides,
  };
  return { attemptId: id, document };
}

const emptyTotals = {
  attempts: 0, estimate_cents: 0, billed_cents: 0, allocated_cents: 0,
  running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
};

const aliceStartedRows: StoredRow[] = [
  makeRow(55, {
    attempt_key: "tie-a",
    feature: "harbor_run",
    started_at: "2026-11-15T12:00:00.500000Z",
    estimate: { cents: 0, state: "value" },
    billed: { cents: 0, state: "value" },
    allocated: { cents: 0, state: "value" },
    parts: [{ part: "gpu:nvidia-l4", billed_cents: 0, allocated_cents: 0 }],
  }),
  makeRow(54, {
    attempt_key: "tie-b",
    feature: "harbor_run",
    started_at: "2026-11-15T12:00:00.500000Z",
    estimate: { cents: null, state: "unpriced" },
    billed: { cents: null, state: "pending_export" },
    allocated: { cents: null, state: "pending_export" },
    parts: [],
  }),
  ...Array.from({ length: 53 }, (_, offset) => makeRow(53 - offset)),
];

const platformRows: StoredRow[] = [
  makeRow(56, {
    attempt_key: "run-056",
    feature: "platform_sync",
    started_at: "2026-11-10T10:00:56Z",
    estimate: { cents: 15, state: "value" },
    billed: { cents: -15, state: "value" },
    allocated: { cents: -15, state: "value" },
    parts: [{ part: "gpu:nvidia-l4", billed_cents: -15, allocated_cents: -15 }],
  }),
];

const replica = vi.hoisted(() => ({
  returned: [] as StoredRow[],
  calls: [] as Array<{ args: ZeroComputeUsageAttemptsArgs | undefined; enabled: boolean }>,
  state: [] as unknown[],
  markups: [] as unknown[],
  month: [] as unknown[],
}));

vi.mock("@/lib/zero-reads", () => ({
  useZeroComputeUsageIndex: () => replica.state,
  useZeroComputeUsageMarkups: () => replica.markups,
  useZeroComputeUsageMonth: () => replica.month,
  useZeroComputeUsagePendingMonths: () => [],
  useZeroComputeUsagePendingViews: () => [],
  useZeroComputeUsageAttempts: (args: ZeroComputeUsageAttemptsArgs | undefined, enabled: boolean) => {
    replica.calls.push({ args, enabled });
    return enabled && args ? replica.returned.slice(0, args.limit) : undefined;
  },
  isZeroRevoked: () => false,
}));

(() => {
  const doc: StoredUsageMonth = {
    ...emptyUsageMonth("2026-11"),
    totals: emptyTotals,
    users: [
      { user_id: "alice", ...emptyTotals, attempts: 55 },
      { user_id: "platform", ...emptyTotals, attempts: 1, estimate_cents: 15, billed_cents: -15, allocated_cents: -15 },
    ],
    user_features: {
      alice: [
        { feature: "harbor_run", ...emptyTotals, attempts: 28 },
        { feature: "trial_eval", ...emptyTotals, attempts: 27 },
      ],
      platform: [
        { feature: "platform_sync", ...emptyTotals, attempts: 1, estimate_cents: 15, billed_cents: -15, allocated_cents: -15 },
      ],
    },
  };
  replica.state = [{ id: "months", ready: true, monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: "2026-11-15" }], ownerKey: "audience:owner" }];
  replica.markups = [
    { markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" },
    { markupId: "m2", multiplier: "2.25", effectiveFrom: "2026-12-04", ownerKey: "audience:owner" },
  ];
  replica.month = [{ month: "2026-11", ownerKey: "audience:owner", document: doc }];
})();

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  replica.calls = [];
  replica.returned = [];
});

/** A fresh query client around the hooks. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The client's provider around the hooks. */
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
it("slices page 1, page 2, and out-of-range page 3 from Zero with hand-checked keys and limits", () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-03T12:00:00Z") });
  const fetchSpy = vi.spyOn(globalThis, "fetch");
  replica.returned = aliceStartedRows;

  const p1 = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 1 }),
    { wrapper: wrapper() },
  );
  expect(replica.calls.at(-1)).toEqual({
    enabled: true,
    args: { month: "2026-11", userId: "alice", sort: "started", limit: 50 },
  });
  expect(p1.result.current.data?.total).toBe(55);
  expect(p1.result.current.data?.page).toBe(1);
  expect(p1.result.current.data?.pageSize).toBe(50);
  expect(p1.result.current.data?.attempts).toHaveLength(50);
  expect(p1.result.current.data?.attempts.slice(0, 4).map((row) => row.attemptKey)).toEqual([
    "tie-a", "tie-b", "run-053", "run-052",
  ]);
  expect(p1.result.current.data?.attempts.at(-1)?.attemptKey).toBe("run-006");
  p1.unmount();

  const p2 = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 2 }),
    { wrapper: wrapper() },
  );
  expect(replica.calls.at(-1)).toEqual({
    enabled: true,
    args: { month: "2026-11", userId: "alice", sort: "started", limit: 55 },
  });
  expect(p2.result.current.data?.attempts.map((row) => row.attemptKey)).toEqual([
    "run-005", "run-004", "run-003", "run-002", "run-001",
  ]);
  expect(p2.result.current.data?.attempts.map((row) => row.attemptId)).toEqual([
    "00000000-0000-4000-8000-000000000005",
    "00000000-0000-4000-8000-000000000004",
    "00000000-0000-4000-8000-000000000003",
    "00000000-0000-4000-8000-000000000002",
    "00000000-0000-4000-8000-000000000001",
  ]);
  p2.unmount();

  const p3 = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: null, sort: "started", page: 3 }),
    { wrapper: wrapper() },
  );
  expect(replica.calls.at(-1)).toEqual({ enabled: false, args: undefined });
  expect(p3.result.current.data).toEqual({ page: 3, pageSize: 50, total: 55, attempts: [] });
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("forwards feature and sort to Zero and matches a hand-built REST response byte for byte", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-03T12:00:00Z") });
  const restJson = {
    page: 1,
    page_size: 50,
    total: 28,
    sort: "estimate",
    attempts: [
      {
        attempt_id: "00000000-0000-4000-8000-000000000055",
        attempt_key: "tie-a",
        feature: "harbor_run",
        lane: "gcpbatch",
        phase: "run",
        machine_type: "g2-standard-4",
        source: "live",
        started_at: "2026-11-15T12:00:00.500000Z",
        running_at: null,
        ended_at: "2026-11-10T12:00:00Z",
        outcome: "succeeded",
        reason: null,
        payer: "user",
        payer_rule_version: "v1",
        approximations: [],
        estimate: { cents: 0, at_markup_cents: 0, state: "value" },
        billed: { cents: 0, at_markup_cents: 0, state: "value" },
        allocated: { cents: 0, at_markup_cents: 0, state: "value" },
        parts: [{ part: "gpu:nvidia-l4", billed_cents: 0, allocated_cents: 0 }],
      },
      {
        attempt_id: "00000000-0000-4000-8000-000000000054",
        attempt_key: "tie-b",
        feature: "harbor_run",
        lane: "gcpbatch",
        phase: "run",
        machine_type: "g2-standard-4",
        source: "live",
        started_at: "2026-11-15T12:00:00.500000Z",
        running_at: null,
        ended_at: "2026-11-10T12:00:00Z",
        outcome: "succeeded",
        reason: null,
        payer: "user",
        payer_rule_version: "v1",
        approximations: [],
        estimate: { cents: null, at_markup_cents: null, state: "unpriced" },
        billed: { cents: null, at_markup_cents: null, state: "pending_export" },
        allocated: { cents: null, at_markup_cents: null, state: "pending_export" },
        parts: [],
      },
    ],
  };
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
    new Response(JSON.stringify(restJson), { status: 200 }),
  );
  const expected = await api.fetchUsageAttempts({
    month: "2026-11", userId: "alice", feature: "harbor_run", sort: "estimate", page: 1,
  });
  fetchSpy.mockClear();

  replica.returned = [aliceStartedRows[0]!, aliceStartedRows[1]!];
  const hook = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "alice", feature: "harbor_run", sort: "estimate", page: 1 }),
    { wrapper: wrapper() },
  );
  expect(replica.calls.at(-1)).toEqual({
    enabled: true,
    args: { month: "2026-11", userId: "alice", feature: "harbor_run", sort: "estimate", limit: 28 },
  });
  expect(hook.result.current.data).toEqual(expected);
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("forwards billed and outcome sorts to Zero and renders hand-priced platform attempts", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-03T12:00:00Z") });
  const restPlatformJson = {
    page: 1,
    page_size: 50,
    total: 1,
    sort: "billed",
    attempts: [
      {
        attempt_id: "00000000-0000-4000-8000-000000000056",
        attempt_key: "run-056",
        feature: "platform_sync",
        lane: "gcpbatch",
        phase: "run",
        machine_type: "g2-standard-4",
        source: "live",
        started_at: "2026-11-10T10:00:56Z",
        running_at: null,
        ended_at: "2026-11-10T12:00:00Z",
        outcome: "succeeded",
        reason: null,
        payer: "user",
        payer_rule_version: "v1",
        approximations: [],
        estimate: { cents: 15, at_markup_cents: 23, state: "value" },
        billed: { cents: -15, at_markup_cents: -23, state: "value" },
        allocated: { cents: -15, at_markup_cents: -23, state: "value" },
        parts: [{ part: "gpu:nvidia-l4", billed_cents: -15, allocated_cents: -15 }],
      },
    ],
  };
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
    new Response(JSON.stringify(restPlatformJson), { status: 200 }),
  );
  const expected = await api.fetchUsageAttempts({
    month: "2026-11", userId: "platform", feature: null, sort: "billed", page: 1,
  });
  fetchSpy.mockClear();

  replica.returned = platformRows;
  const billed = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "platform", feature: null, sort: "billed", page: 1 }),
    { wrapper: wrapper() },
  );
  expect(replica.calls.at(-1)).toEqual({
    enabled: true,
    args: { month: "2026-11", userId: "platform", sort: "billed", limit: 1 },
  });
  expect(billed.result.current.data).toEqual(expected);
  billed.unmount();

  const outcome = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId: "platform", feature: null, sort: "outcome", page: 1 }),
    { wrapper: wrapper() },
  );
  expect(replica.calls.at(-1)).toEqual({
    enabled: true,
    args: { month: "2026-11", userId: "platform", sort: "outcome", limit: 1 },
  });
  expect(outcome.result.current.data?.attempts.map((row) => row.attemptId)).toEqual([
    "00000000-0000-4000-8000-000000000056",
  ]);
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("re-prices features and attempts at Pacific midnight when a new markup takes effect, with no GET", () => {
  vi.useFakeTimers({ now: new Date("2026-12-04T07:59:59.999Z") });
  const fetchSpy = vi.spyOn(globalThis, "fetch");
  replica.returned = platformRows;
  const hook = renderHook(() => ({
    features: useUsageFeatures("2026-11", "platform").data,
    attempts: useUsageAttempts({ month: "2026-11", userId: "platform", feature: null, sort: "started", page: 1 }).data,
  }), { wrapper: wrapper() });
  // At 1.5x: 15 cents -> 23 cents, -15 cents -> -23 cents.
  expect(hook.result.current.features?.[0]?.estimate.atMarkupCents).toBe(23);
  expect(hook.result.current.attempts?.attempts[0]?.estimate.atMarkupCents).toBe(23);
  expect(hook.result.current.attempts?.attempts[0]?.billed.atMarkupCents).toBe(-23);

  act(() => vi.advanceTimersByTime(1));
  // At 2.25x: 15 * 2.25 = 33.75 -> 34 cents, -15 * 2.25 = -33.75 -> -34 cents.
  expect(hook.result.current.features?.[0]?.estimate.atMarkupCents).toBe(34);
  expect(hook.result.current.attempts?.attempts[0]?.estimate.atMarkupCents).toBe(34);
  expect(hook.result.current.attempts?.attempts[0]?.billed.atMarkupCents).toBe(-34);
  expect(fetchSpy).not.toHaveBeenCalled();
});
