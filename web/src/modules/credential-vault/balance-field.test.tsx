import { afterEach, describe, expect, it, vi } from "vitest";

import { today } from "./balance-field";

describe("today", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("is the local calendar day as YYYY-MM-DD whatever the locale prints", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 10, 1, 23, 30));
    vi.spyOn(Date.prototype, "toLocaleDateString").mockReturnValue("11/1/2026");

    expect(today()).toBe("2026-11-01");
  });
});
