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
});
