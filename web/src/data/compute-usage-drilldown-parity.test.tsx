import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type { ZeroComputeUsageAttemptsArgs } from "@/lib/zero-reads";
import * as api from "./compute-usage-client";
import { useUsageAttempts, useUsageFeatures } from "./compute-usage-hooks";
import {
  emptyUsageMonth,
  priceAtMarkup,
  type StoredAttemptDocument,
  type StoredUsageMonth,
} from "./compute-usage-stored";

interface StoredRow {
  readonly attemptId: string;
  readonly month: string;
  readonly userId: string;
  readonly feature: string;
  readonly startedAtKey: string;
  readonly attemptKey: string;
  readonly hasEstimate: boolean;
  readonly estimateCents: number;
  readonly hasBilled: boolean;
  readonly billedCents: number;
  readonly outcome: string;
  readonly document: StoredAttemptDocument;
  readonly ownerKey: string;
}

/** Build one stored attempt row matching `attempt_view_rows` in Python. */
function makeRow(index: number, overrides: Partial<StoredRow & { doc: Partial<StoredAttemptDocument> }> = {}): StoredRow {
  const id = `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`;
  const minute = String(Math.floor(index / 60)).padStart(2, "0");
  const second = String(index % 60).padStart(2, "0");
  const startedAtKey = overrides.startedAtKey ?? `2026-11-10T10:${minute}:${second}.000000Z`;
  const startedAt = startedAtKey.replace(".000000Z", "Z");
  const attemptKey = overrides.attemptKey ?? `run-${String(index).padStart(3, "0")}`;
  const feature = overrides.feature ?? (index % 2 === 0 ? "harbor_run" : "trial_eval");
  const estimateCents = overrides.hasEstimate === false ? null : (overrides.estimateCents ?? (index % 5) * 3 - 1);
  const billedCents = overrides.hasBilled === false ? null : (overrides.billedCents ?? (index % 4 === 0 ? null : index - 10));
  const outcome = overrides.outcome ?? (index % 7 === 0 ? "running" : "succeeded");
  const document: StoredAttemptDocument = {
    attempt_id: id,
    attempt_key: attemptKey,
    feature,
    lane: "gcpbatch",
    phase: "run",
    machine_type: "g2-standard-4",
    source: "live",
    started_at: startedAt,
    running_at: null,
    ended_at: outcome === "running" ? null : "2026-11-10T12:00:00Z",
    outcome,
    reason: null,
    payer: outcome === "running" ? null : "user",
    payer_rule_version: outcome === "running" ? null : "v1",
    approximations: [],
    estimate: { cents: estimateCents, state: estimateCents === null ? "unpriced" : "value" },
    billed: { cents: billedCents, state: billedCents === null ? (outcome === "running" ? "running" : "pending_export") : "value" },
    allocated: { cents: billedCents, state: billedCents === null ? (outcome === "running" ? "running" : "pending_export") : "value" },
    parts: billedCents === null ? [] : [{ part: "gpu:nvidia-l4", billed_cents: billedCents, allocated_cents: billedCents }],
    ...overrides.doc,
  };
  return {
    attemptId: id,
    month: "2026-11",
    userId: overrides.userId ?? "alice",
    feature,
    startedAtKey,
    attemptKey,
    hasEstimate: document.estimate.cents !== null,
    estimateCents: document.estimate.cents ?? 0,
    hasBilled: document.billed.cents !== null,
    billedCents: document.billed.cents ?? 0,
    outcome: document.outcome,
    document,
    ownerKey: "audience:owner",
  };
}

/** Order stored attempt rows identically to `computeUsage.attempts` and REST `attempt_page`. */
function queryRows(rows: readonly StoredRow[], args: ZeroComputeUsageAttemptsArgs): StoredRow[] {
  const filtered = rows.filter(
    (row) => row.month === args.month && row.userId === args.userId && (args.feature === undefined || row.feature === args.feature),
  );
  /** Compare two rows in REST's sort order. */
  const compare = (a: StoredRow, b: StoredRow): number => {
    if (args.sort === "estimate") {
      if (a.hasEstimate !== b.hasEstimate) return Number(b.hasEstimate) - Number(a.hasEstimate);
      if (a.estimateCents !== b.estimateCents) return b.estimateCents - a.estimateCents;
    } else if (args.sort === "billed") {
      if (a.hasBilled !== b.hasBilled) return Number(b.hasBilled) - Number(a.hasBilled);
      if (a.billedCents !== b.billedCents) return b.billedCents - a.billedCents;
    } else if (args.sort === "outcome") {
      if (a.outcome !== b.outcome) return b.outcome.localeCompare(a.outcome);
    }
    if (a.startedAtKey !== b.startedAtKey) return b.startedAtKey.localeCompare(a.startedAtKey);
    if (a.attemptKey !== b.attemptKey) return a.attemptKey.localeCompare(b.attemptKey);
    return a.attemptId.localeCompare(b.attemptId);
  };
  return [...filtered].sort(compare).slice(0, args.limit);
}

/** Build REST wire body directly from raw rows and a multiplier, as the API router does. */
function restAttemptsBody(rows: readonly StoredRow[], args: { userId: string; feature: string | null; sort: api.AttemptSort; page: number }, multiplier: string) {
  const all = queryRows(rows, {
    month: "2026-11",
    userId: args.userId,
    ...(args.feature !== null ? { feature: args.feature } : {}),
    sort: args.sort,
    limit: rows.length + 1,
  });
  const first = (args.page - 1) * api.USAGE_ATTEMPTS_PAGE_SIZE;
  /** Price one stored number at *multiplier*. */
  const num = (n: { cents: number | null; state: api.NumberState }) => ({
    cents: n.cents,
    at_markup_cents: n.cents === null ? null : priceAtMarkup(n.cents, multiplier),
    state: n.state,
  });
  return {
    page: args.page,
    page_size: api.USAGE_ATTEMPTS_PAGE_SIZE,
    total: all.length,
    sort: args.sort,
    attempts: all.slice(first, first + api.USAGE_ATTEMPTS_PAGE_SIZE).map(({ document }) => ({
      ...document,
      estimate: num(document.estimate),
      billed: num(document.billed),
      allocated: num(document.allocated),
    })),
  };
}

const emptyTotals = {
  attempts: 0, estimate_cents: 0, billed_cents: 0, allocated_cents: 0,
  running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 0, gpu_allocated_cents: 0,
};

const replica = vi.hoisted(() => ({
  rows: [] as StoredRow[],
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
  useZeroComputeUsageAttempts: (args: ZeroComputeUsageAttemptsArgs | undefined, enabled: boolean) =>
    enabled && args ? queryRows(replica.rows, args) : undefined,
  isZeroRevoked: () => false,
}));

(() => {
  const rows: StoredRow[] = [];
  // 55 attempts for alice (covering page 1 = 50, page 2 = 5, ties, nulls, negatives, running).
  for (let i = 1; i <= 53; i += 1) rows.push(makeRow(i));
  // Explicit startedAt tie broken by attemptKey ascending ("tie-a" before "tie-b").
  rows.push(makeRow(54, { startedAtKey: "2026-11-15T12:00:00.500000Z", attemptKey: "tie-b", feature: "harbor_run", hasEstimate: false, hasBilled: false }));
  rows.push(makeRow(55, { startedAtKey: "2026-11-15T12:00:00.500000Z", attemptKey: "tie-a", feature: "harbor_run", estimateCents: 0, billedCents: 0 }));
  // Platform attempt (`user_id = None` stored as "platform").
  rows.push(makeRow(56, { userId: "platform", feature: "platform_sync", estimateCents: 15, billedCents: -15 }));

  /** Sum stored rows into `StoredTotals`. */
  const sum = (group: readonly StoredRow[]) => ({
    attempts: group.length,
    estimate_cents: group.reduce((acc, row) => acc + (row.document.estimate.cents ?? 0), 0),
    billed_cents: group.reduce((acc, row) => acc + (row.document.billed.cents ?? 0), 0),
    allocated_cents: group.reduce((acc, row) => acc + (row.document.allocated.cents ?? 0), 0),
    running: group.filter((row) => row.outcome === "running").length,
    unpriced: group.filter((row) => row.document.estimate.state === "unpriced").length,
    pending_export: group.filter((row) => row.document.billed.state === "pending_export").length,
    unmatched: 0,
    gpu_billed_cents: group.reduce((acc, row) => acc + (row.document.billed.cents ?? 0), 0),
    gpu_allocated_cents: group.reduce((acc, row) => acc + (row.document.allocated.cents ?? 0), 0),
  });
  const aliceRows = rows.filter((r) => r.userId === "alice");
  const platformRows = rows.filter((r) => r.userId === "platform");
  const aliceHarbor = aliceRows.filter((r) => r.feature === "harbor_run");
  const aliceTrial = aliceRows.filter((r) => r.feature === "trial_eval");
  const doc: StoredUsageMonth = {
    ...emptyUsageMonth("2026-11"),
    totals: emptyTotals,
    users: [
      { user_id: "alice", ...sum(aliceRows) },
      { user_id: "platform", ...sum(platformRows) },
    ],
    user_features: {
      alice: [
        { feature: "harbor_run", ...sum(aliceHarbor) },
        { feature: "trial_eval", ...sum(aliceTrial) },
      ],
      platform: [{ feature: "platform_sync", ...sum(platformRows) }],
    },
  };
  replica.rows = rows;
  replica.state = [{ id: "months", ready: true, monthIndex: [{ month: "2026-11", closed: false, latest_usage_date: "2026-11-15" }], ownerKey: "audience:owner" }];
  replica.markups = [
    { markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01", ownerKey: "audience:owner" },
    { markupId: "m2", multiplier: "2.25", effectiveFrom: "2026-12-04", ownerKey: "audience:owner" },
  ];
  replica.month = [{ month: "2026-11", ownerKey: "audience:owner", document: doc }];
})();

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

/** A fresh query client around the hooks. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The client's provider around the hooks. */
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
it.each([
  ["alice", null, "started", 1],
  ["alice", null, "started", 2],
  ["alice", null, "started", 3],
  ["alice", null, "estimate", 1],
  ["alice", null, "billed", 1],
  ["alice", null, "outcome", 1],
  ["alice", "harbor_run", "estimate", 1],
  ["platform", null, "started", 1],
] as const)("matches REST attempts parity for %s (feature=%s, sort=%s, page=%d) with no GET", async (userId, feature, sort, page) => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-03T12:00:00Z") });
  const restBody = restAttemptsBody(replica.rows, { userId, feature, sort, page }, "1.5");
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(JSON.stringify(restBody), { status: 200 }));
  const expected = await api.fetchUsageAttempts({ month: "2026-11", userId, feature, sort, page });
  fetchSpy.mockClear();

  const hook = renderHook(
    () => useUsageAttempts({ month: "2026-11", userId, feature, sort, page }),
    { wrapper: wrapper() },
  );
  expect(hook.result.current.data).toEqual(expected);
  expect(fetchSpy).not.toHaveBeenCalled();
});

it("re-prices features and attempts at UTC midnight when a new markup takes effect, with no GET", () => {
  vi.useFakeTimers({ now: new Date("2026-12-03T23:59:59.999Z") });
  const fetchSpy = vi.spyOn(globalThis, "fetch");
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
