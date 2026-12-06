import { describe, expect, it, vi } from "vitest";

vi.mock("@/app/(app)/benchmarks/completed-runs-table", () => {
  throw new Error("Shared formatters must not load page components");
});

import type { RoundJudge } from "@/data/dataset-client";

import {
  attemptsCell,
  contributorLines,
  frozenSuffix,
  frozenValuesLabel,
  judgeLines,
  judgesText,
  optionsCell,
  optionsText,
} from "./leaderboard-format";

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

describe("leaderboard table cells", () => {
  // Test titles document these callbacks, matching surrounding tests; repeated prose adds no contract.
  const judge = (over: Partial<RoundJudge>) =>
    ({ backend: "claude-code", model: "claude-haiku-5-5", effort: "provider_default", trialCount: 240, ...over }) as RoundJudge;

  it("names a lone judge by its model, with no harness prefix, default effort or task count", () => {
    expect(judgeLines([judge({})], 240)).toEqual([{ text: "claude-haiku-5-5", count: null }]);
  });

  it("keeps a lone judge's count when it graded fewer tasks than the round holds", () => {
    expect(judgeLines([judge({ trialCount: 237 })], 240)).toEqual([{ text: "claude-haiku-5-5", count: 237 }]);
  });

  it("gives each of several judges a line with the tasks it graded", () => {
    const lines = judgeLines([
      judge({ model: "claude-haiku-4-5-20251001", trialCount: 237 }),
      judge({ model: "claude-opus-4-5-20251101", trialCount: 3 }),
    ], 240);
    expect(lines).toEqual([
      { text: "claude-haiku-4-5-20251001", count: 237 },
      { text: "claude-opus-4-5-20251101", count: 3 },
    ]);
  });

  it("keeps an effort the judge was asked for and a quantization", () => {
    expect(judgeLines([judge({ effort: "high", modelQuantization: "q4" })], 240)).toEqual([
      { text: "claude-haiku-5-5 · q4 · high", count: null },
    ]);
  });

  it("keeps a routed backend, which is where the model is named", () => {
    const routed = judge({ backend: "openai/byok/anthropic/claude-haiku-5-5", model: "task_default", effort: "medium" });
    expect(judgeLines([routed], 240)).toEqual([{ text: "anthropic/claude-haiku-5-5/task_default · medium", count: null }]);
  });

  it("shows extra attempts as a plus figure and explains it in the hover text", () => {
    expect(attemptsCell(247, 240)).toEqual({ text: "247 (+7)", title: "7 extra attempts" });
    expect(attemptsCell(240, 240)).toEqual({ text: "240" });
  });

  it("gives a contributor's task count where several people split the round or one covers part of it", () => {
    expect(contributorLines([{ name: "Ada", taskCount: 240 }], 240)).toEqual([{ text: "Ada", count: null }]);
    expect(contributorLines([{ name: "Ada", taskCount: 150 }], 240)).toEqual([{ text: "Ada", count: 150 }]);
    expect(contributorLines([{ name: "Ada", taskCount: 150 }, { name: "Bo", taskCount: 90 }], 240)).toEqual([
      { text: "Ada", count: 150 },
      { text: "Bo", count: 90 },
    ]);
    expect(contributorLines([], 240)).toEqual([]);
  });

  it("drops a reasoning option that only repeats the Reasoning cell", () => {
    expect(optionsCell({ reasoning_effort: "high" }, { reasoningEffort: "high" })).toBe("—");
    expect(optionsCell({ max_turns: 80, reasoning_effort: "medium" }, { reasoningEffort: "medium" })).toBe("max_turns=80");
    expect(optionsCell({ reasoning_effort: "high" }, { reasoningEffort: "low" })).toBe('reasoning_effort="high"');
    expect(optionsCell({}, { reasoningEffort: null })).toBe("—");
  });

  it("keeps a requested reasoning option when the Reasoning cell shows a different effective level", () => {
    const ranAtMedium = { reasoningEffort: "high", effectiveReasoningEffort: "medium" };
    expect(optionsCell({ reasoning_effort: "high" }, ranAtMedium)).toBe('reasoning_effort="high"');
    expect(optionsCell({ reasoning_effort: "provider_default" }, { reasoningEffort: "provider_default" })).toBe("—");
  });
});
