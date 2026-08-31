import { describe, expect, it } from "vitest";

import { runGroupsPollingInterval } from "./run-groups-hooks";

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
