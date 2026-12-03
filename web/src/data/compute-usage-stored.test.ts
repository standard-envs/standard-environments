import { expect, it } from "vitest";

import { nextUsageBoundary, priceAtMarkup } from "./compute-usage-stored";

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

it("starts a future markup at UTC midnight and ignores ones already in effect", () => {
  const markups = [
    { markupId: "a", multiplier: "2.0", effectiveFrom: "2026-08-01" },
    { markupId: "b", multiplier: "1.5", effectiveFrom: "2026-11-14" },
  ];
  expect(new Date(nextUsageBoundary(markups, Date.parse("2026-11-13T23:00:00Z"))).toISOString()).toBe("2026-11-14T00:00:00.000Z");
  expect(new Date(nextUsageBoundary(markups, Date.parse("2026-11-14T00:00:00Z"))).toISOString()).toBe("2026-12-01T08:00:00.000Z");
});
