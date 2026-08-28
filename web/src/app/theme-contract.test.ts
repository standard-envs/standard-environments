import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

const css = readFileSync(join(process.cwd(), "src/app/globals.css"), "utf8");

describe("light theme design contract", () => {
  it("keeps the application canvas white", () => {
    expect(css).toMatch(/\[data-theme="light"\]\s*\{[\s\S]*?--bg:\s*oklch\(1 0 0\)/);
    expect(css).toMatch(/\[data-theme="light"\] \.app-atmosphere\s*\{\s*background:\s*var\(--bg\)/);
  });

  it("does not use the accent for light-mode section headings", () => {
    expect(css).toMatch(
      /\[data-theme="light"\] \.section-label\s*\{\s*color:\s*var\(--text\)/,
    );
  });
});
