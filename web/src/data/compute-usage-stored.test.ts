import { expect, it } from "vitest";
import { usageAttempts, usageFeature } from "./compute-usage-client";

import {
  attemptsTotal,
  currentMarkup,
  emptyUsageMonth,
  lastUsageBoundary,
  nextUsageBoundary,
  priceAtMarkup,
  storedAttemptsWire,
  storedFeaturesWire,
  type StoredAttemptDocument,
  type StoredUsageMonth,
} from "./compute-usage-stored";

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
it("prices whole cents with halves away from zero, as Markup.price does", () => {
  expect([15, -15, 14, -14, 1, -1, 0].map((cents) => priceAtMarkup(cents, "1.5"))).toEqual([23, -23, 21, -21, 2, -2, 0]);
  expect([10, -10, 7].map((cents) => priceAtMarkup(cents, "1.35"))).toEqual([14, -14, 9]);
  expect(priceAtMarkup(7, "2")).toBe(14);
  expect(priceAtMarkup(10, "1.3500")).toBe(14);
});

it("ends a month at the bill day's midnight in daylight time and in standard time", () => {
  // October ends at 07:00 UTC (PDT); November at 08:00 UTC (PST).
  expect(new Date(nextUsageBoundary([], Date.parse("2026-10-31T12:00:00Z"))).toISOString()).toBe("2026-11-01T07:00:00.000Z");
  expect(new Date(nextUsageBoundary([], Date.parse("2026-11-30T12:00:00Z"))).toISOString()).toBe("2026-12-01T08:00:00.000Z");
  expect(new Date(nextUsageBoundary([], Date.parse("2026-12-31T23:00:00Z"))).toISOString()).toBe("2027-01-01T08:00:00.000Z");
});

it("starts a future markup at Pacific midnight and ignores ones already in effect", () => {
  const markups = [
    { markupId: "a", multiplier: "2.0", effectiveFrom: "2026-08-01" },
    { markupId: "b", multiplier: "1.5", effectiveFrom: "2026-11-14" },
  ];
  expect(new Date(nextUsageBoundary(markups, Date.parse("2026-11-14T01:00:00Z"))).toISOString()).toBe("2026-11-14T08:00:00.000Z");
  expect(currentMarkup(markups, Date.parse("2026-11-14T07:59:59Z"))?.markupId).toBe("a");
  expect(currentMarkup(markups, Date.parse("2026-11-14T08:00:00Z"))?.markupId).toBe("b");
  expect(new Date(lastUsageBoundary(markups, Date.parse("2026-11-14T08:00:00Z"))).toISOString()).toBe("2026-11-14T08:00:00.000Z");
  expect(new Date(nextUsageBoundary(markups, Date.parse("2026-11-14T08:00:00Z"))).toISOString()).toBe("2026-12-01T08:00:00.000Z");
});

it.each([
  ["2026-03-08", "2026-03-08T08:00:00Z"],
  ["2026-03-09", "2026-03-09T07:00:00Z"],
  ["2026-11-01", "2026-11-01T07:00:00Z"],
  ["2026-11-02", "2026-11-02T08:00:00Z"],
])("uses Pacific midnight on %s", (day, boundary) => {
  const markups = [{ markupId: "m", multiplier: "1.5", effectiveFrom: day }];
  const start = Date.parse(boundary);
  expect(currentMarkup(markups, start - 1)).toBeNull();
  expect(currentMarkup(markups, start)?.markupId).toBe("m");
  expect(nextUsageBoundary(markups, start - 1)).toBe(start);
  expect(lastUsageBoundary(markups, start)).toBe(start);
});

it("maps stored user features and total counts with half-up markup or null markup", () => {
  const base = emptyUsageMonth("2026-11");
  const totals = {
    attempts: 3, estimate_cents: 15, billed_cents: -15, allocated_cents: 0,
    running: 0, unpriced: 0, pending_export: 0, unmatched: 0, gpu_billed_cents: 5, gpu_allocated_cents: 0,
  };
  const doc: StoredUsageMonth = {
    ...base,
    users: [{ user_id: "alice", ...totals, attempts: 4 }],
    user_features: {
      alice: [
        { feature: "harbor_run", ...totals },
        { feature: "trial_eval", ...totals, attempts: 1, estimate_cents: 1 },
      ],
    },
  };
  const markup = { markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01" };
  expect(storedFeaturesWire(doc, "alice", markup)).toMatchObject([
    { feature: "harbor_run", estimate_at_markup_cents: 23, billed_at_markup_cents: -23, allocated_at_markup_cents: 0 },
    { feature: "trial_eval", estimate_at_markup_cents: 2 },
  ]);
  expect(usageFeature(storedFeaturesWire(doc, "alice", markup)[0]).chargedCents).toBeUndefined();
  const updated = { ...doc, user_features: { alice: [{ feature: "harbor_run", ...totals, charged_cents: 17 }] } };
  expect(usageFeature(storedFeaturesWire(updated, "alice", markup)[0])).toMatchObject({ chargedCents: 17, estimate: { atMarkupCents: 23 } });
  expect(storedFeaturesWire(doc, "alice", null)[0]).toMatchObject({
    estimate_at_markup_cents: null, billed_at_markup_cents: null, allocated_at_markup_cents: null,
  });
  expect(storedFeaturesWire(doc, "bob", markup)).toEqual([]);
  // Inherited Object.prototype keys must not match or throw on deep links.
  for (const key of ["constructor", "toString", "__proto__"]) {
    expect(storedFeaturesWire(doc, key, markup)).toEqual([]);
    expect(attemptsTotal(doc, key, "harbor_run")).toBe(0);
  }
  expect([
    attemptsTotal(doc, "alice", null),
    attemptsTotal(doc, "alice", "harbor_run"),
    attemptsTotal(doc, "alice", "missing"),
    attemptsTotal(doc, "bob", null),
  ]).toEqual([4, 3, 0, 0]);
});

it("prices stored attempt documents with half-up markup and preserves null cents", () => {
  const doc: StoredAttemptDocument = {
    attempt_id: "00000000-0000-4000-8000-000000000001",
    attempt_key: "run-1",
    feature: "harbor_run",
    lane: "gcpbatch",
    phase: "run",
    machine_type: "g2-standard-4",
    source: "live",
    started_at: "2026-11-10T10:00:00Z",
    running_at: null,
    ended_at: "2026-11-10T10:05:00Z",
    outcome: "succeeded",
    reason: null,
    payer: "user",
    payer_rule_version: "v1",
    approximations: [],
    estimate: { cents: 15, state: "value" },
    billed: { cents: -1, state: "value" },
    allocated: { cents: null, state: "pending_export" },
    parts: [{ part: "gpu:nvidia-l4", billed_cents: -1, allocated_cents: null }],
  };
  const markup = { markupId: "m1", multiplier: "1.5", effectiveFrom: "2026-08-01" };
  const priced = storedAttemptsWire([{ document: doc }], { page: 1, pageSize: 50, total: 1, sort: "started" }, markup);
  expect(priced.attempts[0]).toMatchObject({
    estimate: { cents: 15, at_markup_cents: 23, state: "value" },
    billed: { cents: -1, at_markup_cents: -2, state: "value" },
    allocated: { cents: null, at_markup_cents: null, state: "pending_export" },
  });
  expect(usageAttempts(priced).attempts[0].chargeCents).toBeUndefined();
  const charged = storedAttemptsWire([{ document: { ...doc, charge_cents: 0 } }], { page: 1, pageSize: 50, total: 1, sort: "started" }, markup);
  expect(usageAttempts(charged).attempts[0]).toMatchObject({ chargeCents: 0, estimate: { atMarkupCents: 23 } });
  const unpriced = storedAttemptsWire([{ document: doc }], { page: 1, pageSize: 50, total: 1, sort: "started" }, null);
  expect(unpriced.attempts[0]).toMatchObject({
    estimate: { cents: 15, at_markup_cents: null, state: "value" },
    billed: { cents: -1, at_markup_cents: null, state: "value" },
    allocated: { cents: null, at_markup_cents: null, state: "pending_export" },
  });
});
