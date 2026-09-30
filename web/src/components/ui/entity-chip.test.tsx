import { describe, expect, it } from "vitest";

import { paletteForEntity } from "./entity-chip";

describe("EntityChip", () => {
  it("spreads a realistic roster across the palette", () => {
    const colors = new Set(
      [
        ["harness", "codex"],
        ["harness", "antigravity-cli"],
        ["harness", "trae-agent"],
        ["model", "openai/gpt-5.6-sol"],
        ["model", "google/gemini-3.7-flash-medium"],
        ["provider", "openrouter"],
      ].map(([kind, value]) =>
        paletteForEntity(kind as "harness" | "model" | "provider", value),
      ),
    );

    expect(colors.size).toBeGreaterThanOrEqual(4);
  });
});
