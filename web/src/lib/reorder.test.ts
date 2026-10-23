import { describe, expect, it } from "vitest";

import { dropIndex, moveTo } from "@/lib/reorder";

const ORDER = ["a", "b", "c", "d"] as const;

describe("moveTo", () => {
  it("moves an id up, down, to the top and to the bottom", () => {
    expect(moveTo(ORDER, "c", 1)).toEqual(["a", "c", "b", "d"]);
    expect(moveTo(ORDER, "a", 2)).toEqual(["b", "c", "a", "d"]);
    expect(moveTo(ORDER, "d", 0)).toEqual(["d", "a", "b", "c"]);
    expect(moveTo(ORDER, "a", 3)).toEqual(["b", "c", "d", "a"]);
  });

  it("clamps an index past either end", () => {
    expect(moveTo(ORDER, "b", -5)).toEqual(["b", "a", "c", "d"]);
    expect(moveTo(ORDER, "b", 99)).toEqual(["a", "c", "d", "b"]);
  });

  it("returns the same order for a move in place or an unknown id", () => {
    expect(moveTo(ORDER, "b", 1)).toBe(ORDER);
    expect(moveTo(ORDER, "z", 0)).toBe(ORDER);
  });
});

describe("dropIndex", () => {
  it("lands before or after the target, counting the dragged row's own slot", () => {
    expect(dropIndex(ORDER, "a", "c", false)).toBe(1);
    expect(dropIndex(ORDER, "a", "c", true)).toBe(2);
    expect(dropIndex(ORDER, "d", "b", false)).toBe(1);
    expect(dropIndex(ORDER, "d", "b", true)).toBe(2);
  });

  it("keeps the current index for a drop onto either edge of the dragged row or its neighbour", () => {
    expect(dropIndex(ORDER, "b", "b", true)).toBe(1);
    expect(dropIndex(ORDER, "b", "a", true)).toBe(1);
    expect(dropIndex(ORDER, "b", "c", false)).toBe(1);
  });

  it("keeps the current index when the target is not in the order", () => {
    expect(dropIndex(ORDER, "b", "z", true)).toBe(1);
  });
});
