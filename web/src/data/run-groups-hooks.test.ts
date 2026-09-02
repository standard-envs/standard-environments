import { describe, expect, it } from "vitest";

import {
  runGroupLineagePollingInterval,
  runGroupRetryLineagePollingInterval,
  runGroupsPollingInterval,
} from "./run-groups-hooks";

describe("run group polling cadence", () => {
  it.each([
    ["queued", [{ progress: { queuedCount: 1, runningCount: 0 } }], 5_000],
    ["running", [{ progress: { queuedCount: 0, runningCount: 1 } }], 5_000],
    ["empty", [], 30_000],
    ["terminal", [{ progress: { queuedCount: 0, runningCount: 0 } }], 30_000],
  ] as const)("polls a %s page at the bounded cadence", (_name, items, interval) => {
    expect(runGroupsPollingInterval(items)).toBe(interval);
  });
});

describe("operator retry lineage polling cadence", () => {
  it.each([
    [
      "active",
      true,
      [{ status: "running", isCurrent: true, automaticRetryDecision: null }],
      5_000,
    ],
    [
      "unclassified failure",
      true,
      [{ status: "failed", isCurrent: true, automaticRetryDecision: null }],
      5_000,
    ],
    [
      "classified failure",
      true,
      [
        {
          status: "failed",
          isCurrent: true,
          automaticRetryDecision: "retry_count_exhausted",
        },
      ],
      false,
    ],
    [
      "disabled",
      false,
      [{ status: "running", isCurrent: true, automaticRetryDecision: null }],
      false,
    ],
  ] as const)("%s full lineage uses the expected cadence", (_name, enabled, items, interval) => {
    expect(runGroupRetryLineagePollingInterval(items, enabled)).toBe(interval);
  });
});

describe("run group lineage polling cadence", () => {
  it.each([
    ["pending", true, [{ status: "pending", isCurrent: true }], 5_000],
    ["running", true, [{ status: "running", isCurrent: true }], 5_000],
    ["terminal", true, [{ status: "succeeded", isCurrent: true }], 30_000],
    ["empty", true, [], 30_000],
    ["disabled", false, [{ status: "running", isCurrent: true }], false],
  ] as const)(
    "%s lineage uses the expected bounded cadence",
    (_name, enabled, items, interval) => {
      expect(runGroupLineagePollingInterval(items, enabled)).toBe(interval);
    },
  );

  it("ignores an active status retained on a superseded execution", () => {
    expect(
      runGroupLineagePollingInterval(
        [{ status: "running", isCurrent: false }],
        true,
      ),
    ).toBe(30_000);
  });
});
