import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { compile } from "tailwindcss";
import { describe, expect, it } from "vitest";

import { buttonVariants } from "@/components/ui/button";

type Lab = [number, number, number];
type Tokens = Record<string, string>;
type Theme = "light" | "dark";

const css = readFileSync("src/app/globals.css", "utf8");
const heroui = readFileSync("node_modules/@heroui/styles/dist/themes/default/variables.css", "utf8");
const SURFACES = ["bg", "panel", "elev", "elev2"];
const STATES = ["ok", "err", "warn", "model", "cost"];

/** Collect the custom properties `sheet` sets on a root element carrying `theme`, later rules winning. */
function declared(sheet: string, theme: Theme): Tokens {
  const rules = [...sheet.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{};]+)\{([^{}]*)\}/g)];
  const root = [":root", "[data-theme]", `[data-theme="${theme}"]`];
  return Object.fromEntries(rules
    .filter(([, selectors]) => selectors.split(",").some((selector) => root.includes(selector.trim())))
    .flatMap(([, , body]) => [...body.matchAll(/--([\w-]+):\s*([^;]+);/g)].map((match) => [match[1], match[2].trim()])));
}

/** Convert an opaque sRGB hex or oklch() color to OKLab. */
function lab(color: string): Lab {
  if (!color.startsWith("#")) {
    const [l, c, h] = color.match(/[\d.]+%?/g)!.map((part) => part.endsWith("%") ? parseFloat(part) / 100 : Number(part));
    return [l, c * Math.cos(h * Math.PI / 180), c * Math.sin(h * Math.PI / 180)];
  }
  const [r, g, b] = color.slice(1).match(/../g)!.map((channel) => {
    const value = parseInt(channel, 16) / 255;
    return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  });
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  return [0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s,
    1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
    0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s];
}

/** Resolve aliases and color-mix() to an OKLab color and its opacity. */
function resolve(tokens: Tokens, value: string): { color: Lab; alpha: number } {
  const alias = value.match(/^var\(--([\w-]+)\)$/);
  if (alias) return resolve(tokens, tokens[alias[1]]);
  const mix = value.match(/^color-mix\(in oklab, (.+?) ([\d.]+)%, (.+?)(?: ([\d.]+)%)?\)$/);
  if (!mix) return { color: lab(value), alpha: 1 };
  const first = resolve(tokens, mix[1]);
  if (mix[3] === "transparent") return { color: first.color, alpha: Number(mix[2]) / 100 };
  const second = resolve(tokens, mix[3]);
  const [p, q] = [Number(mix[2]), Number(mix[4] ?? 100 - Number(mix[2]))];
  return { color: first.color.map((part, i) => (part * p + second.color[i] * q) / (p + q)) as Lab, alpha: 1 };
}

/** Convert an OKLab color to gamma-encoded sRGB channels from 0 to 1. */
function srgb([l, a, b]: Lab): number[] {
  const x = (l + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const y = (l - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const z = (l - 0.0894841775 * a - 1.291485548 * b) ** 3;
  return [4.0767416621 * x - 3.3077115913 * y + 0.2309699292 * z,
    -1.2684380046 * x + 2.6097574011 * y - 0.3413193965 * z,
    -0.0041960863 * x - 0.7034186147 * y + 1.707614701 * z]
    .map((channel) => Math.max(0, Math.min(1, channel)))
    .map((channel) => channel <= 0.0031308 ? channel * 12.92 : 1.055 * channel ** (1 / 2.4) - 0.055);
}

/** Return the value `property` takes in the one globals.css rule whose selector list names `selector`. */
function ruleValue(selector: string, property: string): string {
  const rules = [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{};]+)\{([^{}]*)\}/g)]
    .filter(([, selectors]) => selectors.split(",").some((each) => each.trim() === selector));
  expect(rules, selector).toHaveLength(1);
  return rules[0][2].match(new RegExp(`(?:^|[;\\s])${property}:\\s*([^;]+);`))![1].trim();
}

/** Return the WCAG contrast of two tokens, with an optional translucent `wash` laid over the surface. */
function contrast(tokens: Tokens, ink: string, surface: string, wash?: string): number {
  /** Return a token's opaque sRGB channels. */
  const paint = (name: string) => srgb(resolve(tokens, `var(--${name})`).color);
  let under = paint(surface);
  if (wash) {
    const { color, alpha } = resolve(tokens, `var(--${wash})`);
    under = srgb(color).map((channel, i) => channel * alpha + under[i] * (1 - alpha));
  }
  const [low, high] = [paint(ink), under].map((channels) => channels
    .map((channel) => channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4)
    .reduce((sum, channel, i) => sum + channel * [0.2126, 0.7152, 0.0722][i], 0)).sort((a, b) => a - b);
  return (high + 0.05) / (low + 0.05);
}

describe.each<Theme>(["dark", "light"])("%s theme", (theme) => {
  const installed = declared(heroui, theme);
  const tokens = { ...installed, ...declared(css, theme) };

  it.each([["bg", "background"], ["panel", "surface"], ["elev", "surface-secondary"], ["elev2", "default"],
    ["text", "foreground"], ["border-soft", "separator"], ["border", "border"], ["accent-fg", "accent-foreground"]])(
    "takes --%s from HeroUI's --%s", (ours, theirs) => {
      expect(resolve(tokens, `var(--${ours})`)).toEqual(resolve(installed, `var(--${theirs})`));
    });

  it.each(SURFACES)("keeps text readable on %s", (surface) => {
    for (const ink of ["text", "muted", "faint", "accent-soft-foreground", "link", ...STATES]) {
      expect(contrast(tokens, ink, surface), `${ink} on ${surface}`).toBeGreaterThanOrEqual(4.5);
    }
    for (const [ink, wash] of [["accent-soft-foreground", "accent-dim"], ...STATES.map((state) => [state, `${state}-dim`])]) {
      expect(contrast(tokens, ink, surface, wash), `${ink} on ${wash} over ${surface}`).toBeGreaterThanOrEqual(4.5);
    }
  });

  it.each(SURFACES)("distinguishes input boundaries on %s", (surface) => {
    expect(contrast(tokens, "field-border", surface)).toBeGreaterThanOrEqual(3);
  });

  it.each(["accent", "danger"])("keeps labels readable on a solid %s fill, at rest and on hover", (fill) => {
    for (const state of [fill, `${fill}-hover`]) {
      expect(contrast(tokens, `${fill}-foreground`, state), state).toBeGreaterThanOrEqual(4.5);
    }
  });

  it("keeps a secondary button's label readable on its soft blue fill, at rest and on hover", () => {
    for (const fill of ["action-soft", "action-soft-hover"]) {
      expect(Object.keys(tokens)).toContain(fill);
      expect(contrast(tokens, "action-soft-fg", fill), fill).toBeGreaterThanOrEqual(4.5);
    }
  });

  it.each(["keyword", "string", "attr", "comment", "number", "literal", "title", "built_in"])(
    "keeps %s source tokens readable on a white or charcoal panel", (token) => {
      const ink = ruleValue(`.harness-code .hljs-${token}`, "color").replace(/^var\(--|\)$/g, "");
      // Tailwind's --color-* names resolve at the root, so a nested theme would keep the page's color.
      expect(Object.keys(tokens)).toContain(ink);
      expect(contrast(tokens, ink, "panel")).toBeGreaterThanOrEqual(4.5);
    });

  it("steps a table's header off its rows and keeps the header text readable", () => {
    const fills = { ...tokens, head: ruleValue(":where(thead)", "background-color"), rows: ruleValue(":where(table)", "background-color") };
    expect(contrast(fills, "head", "rows"), "header against rows").toBeGreaterThan(1.05);
    for (const ink of ["text", "muted", "faint"]) expect(contrast(fills, ink, "head"), ink).toBeGreaterThanOrEqual(4.5);
  });

  // Not elev2: only header rows use it, and the hover rule matches body rows.
  it.each(["bg", "panel", "elev"])("shows a hovered table row on %s and keeps its links readable", (surface) => {
    const row = { ...tokens, hover: ruleValue("main table tbody tr:hover", "background") };
    expect(contrast(row, surface, surface, "hover"), "hovered against resting").toBeGreaterThan(1.05);
    expect(contrast(row, "link", surface, "hover")).toBeGreaterThanOrEqual(4.5);
  });
});

it("insets a row's first cell, except one that spans the table to size its own content", () => {
  const selector = css.match(/:where\(tr > [^{]+/)?.[0].trim() ?? "none";
  const table = document.createElement("table");
  table.innerHTML = "<thead><tr><th></th><th></th></tr></thead><tbody><tr><td></td><td></td></tr><tr><td colspan='2'></td></tr></tbody>";
  expect([...table.querySelectorAll("th, td")].map((cell) => cell.matches(selector))).toEqual([true, false, true, false, false]);
  expect(ruleValue(selector, "padding-inline-start")).toBe("8px");
});

it("writes accent and danger text in the readable ink, and gives accent and secondary buttons their fills", async () => {
  const theme = css.match(/@theme inline \{[^}]*\}/)![0];
  const built = (await compile(`${theme}\n@tailwind utilities;`)).build(["text-accent", "bg-accent", "text-danger",
    ...buttonVariants({ variant: "secondary" }).split(" ")]);
  expect(built).toMatch(/\.text-accent \{\s*color: var\(--accent-soft-foreground\)/);
  expect(built).toMatch(/\.bg-accent \{\s*background-color: var\(--accent\)/);
  expect(built).toMatch(/\.text-danger \{\s*color: var\(--err\)/);
  expect(built).toMatch(/background-color: var\(--action-soft\)/);
  expect(built).toMatch(/background-color: var\(--action-soft-hover\)/);
  expect(built).toMatch(/color: var\(--action-soft-fg\)/);
});

it("marks every white paper and docs surface as a light theme, so HeroUI recomputes its colors there", () => {
  const files = readdirSync("src", { recursive: true, encoding: "utf8" }).filter((path) => /(?<!\.test)\.tsx$/.test(path));
  const surfaces = files.flatMap((path) => [...readFileSync(join("src", path), "utf8")
    .matchAll(/<\w+(?:[^<>]|=>)*?className=(?:[^<>]|=>)*?(?:(?<=["'`\s])paper(?=["'`\s])|\.docsSurface)(?:[^<>]|=>)*>/g)].map((match) => `${path}: ${match[0]}`));
  expect(surfaces.length).toBeGreaterThanOrEqual(9);
  expect(surfaces.filter((tag) => !tag.includes('data-theme="light"'))).toEqual([]);
});

it("turns the docs page white whichever stylesheet loads first, and keeps its hover fill off its panels", () => {
  const sheet = readFileSync("src/components/docs/docs-surface.module.css", "utf8");
  const surface = sheet.match(/\.docsSurface\[data-theme\] \{[^}]*\}/)?.[0].replace(".docsSurface", "") ?? "";
  const tokens = { ...declared(heroui, "light"), ...declared(css, "light"), ...declared(surface, "light") };
  expect(tokens.bg).toBe("var(--white)");
  expect(resolve(tokens, "var(--elev)")).not.toEqual(resolve(tokens, "var(--panel)"));
});
