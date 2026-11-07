import { afterEach, expect, it, vi } from "vitest";
import { refusalDelay } from "./stream-backoff";

afterEach(() => vi.restoreAllMocks());

it("doubles from 2 s to a 30 s cap with up to 25% jitter", () => {
  vi.spyOn(Math, "random").mockReturnValue(0);
  expect([0, 1, 2, 3, 4, 5, 9].map((n) => refusalDelay(n))).toEqual([
    2000, 4000, 8000, 16000, 30000, 30000, 30000,
  ]);
  vi.spyOn(Math, "random").mockReturnValue(0.999);
  expect(refusalDelay(0)).toBeCloseTo(2000 * (1 + 0.999 / 4), 6);
  expect(refusalDelay(9)).toBeCloseTo(30000 * (1 + 0.999 / 4), 6);
});
