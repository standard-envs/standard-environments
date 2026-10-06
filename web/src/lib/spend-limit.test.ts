import { describe, expect, it } from "vitest";

import { spendLimitBlankHelp, spendLimitPlaceholder, spendLimitRefusal } from "./spend-limit";

describe("spendLimitRefusal", () => {
  it("allows a blank box and any amount above zero", () => {
    expect(spendLimitRefusal("")).toBeNull();
    expect(spendLimitRefusal("  ")).toBeNull();
    expect(spendLimitRefusal("0.5")).toBeNull();
    expect(spendLimitRefusal("250")).toBeNull();
  });

  it.each(["0", "-3", "abc", "1e999"])("refuses %j", (typed) => {
    expect(spendLimitRefusal(typed)).toBe(
      "Enter a dollar amount above zero for the spend limit.",
    );
  });
});

describe("what a blank spend box means", () => {
  it("names the Settings number when there is one", () => {
    expect(spendLimitPlaceholder(3)).toBe("$3.00 from Settings");
    expect(spendLimitBlankHelp(3)).toBe("Leave blank to use your Settings limit of $3.00.");
  });

  it("says no limit only when Settings is known to have none", () => {
    expect(spendLimitPlaceholder(null)).toBe("No limit");
    expect(spendLimitBlankHelp(null)).toBe("Leave blank for no limit.");
  });

  it("does not claim no limit before the Settings number is read", () => {
    expect(spendLimitPlaceholder(undefined)).toBe("Settings limit");
    expect(spendLimitBlankHelp(undefined)).toBe("Leave blank to use your Settings limit.");
  });
});
