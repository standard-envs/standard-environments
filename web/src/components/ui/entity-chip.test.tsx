import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { EntityChip, paletteForEntity } from "./entity-chip";

describe("EntityChip model name", () => {
  // The run header badge: `self_hosted_canonical_model` writes this id.
  const stored = "self-hosted/unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF";

  it("shows a self-hosted model without its routing prefix, full id on hover", () => {
    render(<EntityChip kind="model" value={stored} />);
    const chip = screen.getByText("NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF");
    expect(chip).toHaveAttribute("title", stored);
    expect(chip.getAttribute("data-palette")).toBe(paletteForEntity("model", stored));
  });

  it("shows a routed model alone and leaves other kinds as stored", () => {
    render(
      <>
        <EntityChip kind="model" value="openrouter/anthropic/claude-x" />
        <EntityChip kind="agent" value="self-hosted/unsloth/x" />
      </>,
    );
    expect(screen.getByText("anthropic/claude-x")).toHaveAttribute("title", "openrouter/anthropic/claude-x");
    expect(screen.getByText("self-hosted/unsloth/x")).toBeInTheDocument();
  });
});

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
