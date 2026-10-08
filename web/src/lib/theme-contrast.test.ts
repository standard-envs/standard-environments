import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const css = readFileSync("src/app/globals.css", "utf8");

/** Convert an opaque theme color to WCAG relative luminance. */
function luminance(color: string): number {
  let rgb: number[];
  if (color.startsWith("#")) {
    rgb = color.slice(1).match(/../g)!.map((channel) => {
      const value = parseInt(channel, 16) / 255;
      return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
    });
  } else {
    const [l, c, h] = color.match(/[\d.]+/g)!.map(Number);
    const a = c * Math.cos(h * Math.PI / 180);
    const b = c * Math.sin(h * Math.PI / 180);
    const x = (l + 0.3963377774 * a + 0.2158037573 * b) ** 3;
    const y = (l - 0.1055613458 * a - 0.0638541728 * b) ** 3;
    const z = (l - 0.0894841775 * a - 1.291485548 * b) ** 3;
    rgb = [4.0767416621 * x - 3.3077115913 * y + 0.2309699292 * z,
      -1.2684380046 * x + 2.6097574011 * y - 0.3413193965 * z,
      -0.0041960863 * x - 0.7034186147 * y + 1.707614701 * z];
  }
  return rgb.reduce((sum, channel, index) => sum + Math.max(0, Math.min(1, channel)) * [0.2126, 0.7152, 0.0722][index], 0);
}

/** Resolve theme aliases before comparing their rendered colors. */
function contrast(tokens: Record<string, string>, first: string, second: string): number {
  /** Follow semantic color aliases to their opaque palette value. */
  const resolve = (name: string): number => {
    const color = tokens[name];
    return color.startsWith("var(") ? resolve(color.slice(6, -1)) : luminance(color);
  };
  const [low, high] = [resolve(first), resolve(second)].sort((a, b) => a - b);
  return (high + 0.05) / (low + 0.05);
}

for (const [theme, selector] of [["dark", ":root"], ["light", '[data-theme="light"]']]) {
  const base = css.slice(css.indexOf(":root {"), css.indexOf('\n[data-theme="light"]'));
  const block = css.slice(css.indexOf(`${selector} {`)).split("}")[0];
  const tokens = Object.fromEntries([...`${base}\n${block}`.matchAll(/--([\w-]+):\s*([^;]+);/g)].map((match) => [match[1], match[2]]));
  describe(`${theme} theme contrast`, () => {
    it.each(["bg", "panel", "elev", "elev2"])("keeps text readable on %s", (surface) => {
      for (const text of ["text", "muted", "faint", "accent", "ok", "err", "warn", "model", "cost"]) {
        expect(contrast(tokens, text, surface), `${text} on ${surface}`).toBeGreaterThanOrEqual(4.5);
      }
    });
    it("distinguishes input boundaries and primary button labels", () => {
      expect(contrast(tokens, "field-border", "elev")).toBeGreaterThanOrEqual(3);
      expect(contrast(tokens, "accent-fg", "accent")).toBeGreaterThanOrEqual(4.5);
    });
  });
}
