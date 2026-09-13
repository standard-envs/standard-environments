import { describe, expect, it } from "vitest";

import { modelTokenPriceLabel } from "./model-pricing";

describe("modelTokenPriceLabel", () => {
  it("preserves positive prices at the 18-fractional-digit contract boundary", () => {
    expect(
      modelTokenPriceLabel({
        inputUsdPerToken: "0.0000000000004",
        outputUsdPerToken: "1e-18",
      }),
    ).toBe("$0.0000004 input · $0.000000000001 output / 1M tokens");
  });

  it("normalizes zero before expanding a valid positive exponent", () => {
    expect(
      modelTokenPriceLabel({
        inputUsdPerToken: "0E+999999999",
        outputUsdPerToken: "0",
      }),
    ).toBe("$0 input · $0 output / 1M tokens");
  });

  it.each(["1e999999999", "1e-999999999"])(
    "rejects an unsafe exponent (%s) without expanding it",
    (inputUsdPerToken) => {
      expect(
        modelTokenPriceLabel({ inputUsdPerToken, outputUsdPerToken: "0" }),
      ).toBe("pricing unavailable");
    },
  );
});
