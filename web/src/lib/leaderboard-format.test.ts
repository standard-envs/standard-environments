import { describe, expect, it, vi } from "vitest";

vi.mock("@/app/(app)/benchmarks/completed-runs-table", () => {
  throw new Error("Shared formatters must not load page components");
});

import { frozenSuffix, frozenValuesLabel, judgesText, optionsText } from "./leaderboard-format";

describe("shared leaderboard formatting", () => {
  // Test titles document these callbacks, matching surrounding tests; repeated prose adds no contract.
  it("formats configuration evidence without loading page components", () => {
    expect(frozenValuesLabel({ args: ["--ctx", "8192"] })).toEqual(["args --ctx 8192"]);
    expect(frozenSuffix({ modelParameters: { temperature: 0.6 }, modelLoadSettings: { cache: "q8" } }))
      .toBe(" · temperature 0.6 · cache q8");
    expect(frozenSuffix({})).toBe("");
    expect(optionsText({ z: true, a: 1 })).toBe("a=1, z=true");
    expect(optionsText({})).toBe("default");
    expect(judgesText([])).toBe("");
  });

  it("hides a BYOK route prefix from judge labels", () => {
    const judge = {
      backend: "openai/byok/anthropic/claude-haiku-5-5",
      model: "task_default",
      effort: "medium",
      trialCount: 3,
    } as Parameters<typeof judgesText>[0][number];
    expect(judgesText([judge])).toBe(
      "anthropic/claude-haiku-5-5/task_default · medium (3)",
    );
  });
});
