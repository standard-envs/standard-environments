import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { EntityChip, paletteForEntity } from "./entity-chip";

describe("EntityChip", () => {
  it("assigns the same entity a stable palette entry", () => {
    expect(paletteForEntity("model", "openai/gpt-5.6-sol")).toBe(
      paletteForEntity("model", "openai/gpt-5.6-sol"),
    );
  });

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

  it("exposes kind and palette as inspectable design contracts", () => {
    render(<EntityChip kind="harness" value="antigravity-cli" />);

    const chip = screen.getByText("antigravity-cli");
    expect(chip).toHaveAttribute("data-entity-kind", "harness");
    expect(chip).toHaveAttribute(
      "data-palette",
      paletteForEntity("harness", "antigravity-cli"),
    );
  });
});
