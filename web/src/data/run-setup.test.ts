import { describe, expect, it } from "vitest";

import type { JudgeSourceCatalog } from "@/data/client";

import { judgeSelectionEnvironment } from "./run-setup";

// agy's judge list after the 2026-10-02 fold: one base, its tiers, no default tier.
const agy: JudgeSourceCatalog = {
  id: "agy",
  state: "live",
  models: [{ slug: "gemini-3.8-flash", efforts: ["high", "medium", "low"] }],
  label: "agy",
  credentialProvider: "antigravity",
  judgeSelector: "cli_name",
  credentialRequired: true,
};

describe("judgeSelectionEnvironment", () => {
  it("sends the agy judge tier the user picked", () => {
    expect(judgeSelectionEnvironment([agy], "agy", "gemini-3.8-flash", "low")).toEqual({
      REWARDKIT_JUDGE: "agy",
      REWARDKIT_MODEL: "gemini-3.8-flash",
      AGY_MODEL_EFFORT: "low",
    });
  });

  it("falls back to the first listed tier when none is picked", () => {
    expect(judgeSelectionEnvironment([agy], "agy", "gemini-3.8-flash", "")).toEqual({
      REWARDKIT_JUDGE: "agy",
      REWARDKIT_MODEL: "gemini-3.8-flash",
      AGY_MODEL_EFFORT: "high",
    });
  });
});
