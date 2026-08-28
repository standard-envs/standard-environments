import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

const css = readFileSync(join(process.cwd(), "src/app/globals.css"), "utf8");

describe("dark theme contrast contract", () => {
  it("keeps dense secondary text bright enough to scan", () => {
    expect(css).toMatch(/:root\s*\{[\s\S]*?--muted:\s*oklch\(0\.8 0\.02 234\)/);
    expect(css).toMatch(/:root\s*\{[\s\S]*?--faint:\s*oklch\(0\.7 0\.025 235\)/);
  });

  it("uses the active theme for native controls", () => {
    expect(css).toMatch(/:root\s*\{[\s\S]*?color-scheme:\s*dark/);
    expect(css).toMatch(/\[data-theme="light"\]\s*\{[\s\S]*?color-scheme:\s*light/);
  });
});

describe("light theme design contract", () => {
  it("keeps the application canvas white", () => {
    expect(css).toMatch(/\[data-theme="light"\]\s*\{[\s\S]*?--bg:\s*oklch\(1 0 0\)/);
    expect(css).toMatch(/\[data-theme="light"\] \.app-atmosphere\s*\{\s*background:\s*var\(--bg\)/);
  });

  it("does not use the accent for light-mode section headings", () => {
    expect(css).toMatch(
      /\.section-label\s*\{[^}]*color:\s*var\(--text\)/,
    );
  });
});
