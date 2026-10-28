import { expect, it } from "vitest";

import { humanReviewLabel } from "./evaluation-mode";

it("uses only an authoritative ready state for the human-review readiness label", () => {
  expect(humanReviewLabel("ready")).toBe("Ready for human review");
  for (const state of [null, "pending", "invalid", "unavailable", "failed"] as const) {
    expect(humanReviewLabel(state)).not.toBe("Ready for human review");
  }
});
