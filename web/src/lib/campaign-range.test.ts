import { describe, expect, it } from "vitest";

import { lastOpenOrdinal, nextOpenRange, openInRange } from "./campaign-range";

/** Tiles 1 to 10 are taken: zero-based ordinals 0 to 9. */
const taken = Array.from({ length: 10 }, (_unused, ordinal) => ({ ordinal, state: "running" }));

describe("campaign ranges", () => {
  it("counts only open tasks in the range (AE1)", () => {
    expect(openInRange(taken, { first: 5, last: 20 })).toBe(10);
  });

  it("ends a launch at the range's last open task, stepping back over a taken tail", () => {
    expect(lastOpenOrdinal(taken, { first: 1, last: 12 })).toBe(11);
    const tail = [{ ordinal: 8, state: "claimed" }, { ordinal: 9, state: "running" }];
    expect(lastOpenOrdinal(tail, { first: 1, last: 10 })).toBe(7);
  });

  it("counts a task handed back as open", () => {
    expect(openInRange([{ ordinal: 0, state: "open" }], { first: 1, last: 1 })).toBe(1);
  });

  it("spans held tasks to reach the next open ones", () => {
    const held = [{ ordinal: 0, state: "claimed" }, { ordinal: 2, state: "finished" }];

    expect(nextOpenRange(held, 10, 2)).toEqual({ first: 2, last: 4 });
  });

  it("stops at the end of the benchmark", () => {
    expect(nextOpenRange(taken, 12, 5)).toEqual({ first: 11, last: 12 });
  });

  it("has no range when nothing is open", () => {
    expect(nextOpenRange(taken, 10, 3)).toBeNull();
  });
});
