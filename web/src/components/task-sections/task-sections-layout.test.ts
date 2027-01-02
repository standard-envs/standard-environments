import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const css = readFileSync("src/components/task-sections/task-sections.module.css", "utf8");
const component = readFileSync("src/components/task-sections/task-sections.tsx", "utf8");

describe("task section layout", () => {
  it("reflows by the section's own width, which a resizable pane sets, not the window's", () => {
    expect(css).toMatch(/\.root\s*\{[^}]*container: task-section \/ inline-size/);
    expect(css).not.toMatch(/@media\s*\(\s*max-width/);
    expect(css).toMatch(/@container task-section \(max-width: 1050px\)/);
    expect(css).toMatch(/@container task-section \(max-width: 760px\)/);
  });

  it("scrolls the runs table sideways when its columns outgrow the section", () => {
    expect(css).toMatch(/\.runTableCard\s*\{[^}]*overflow-x: auto/);
  });

  it("styles only what the sections render: every class in the module is used", () => {
    const classes = new Set([...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/\.([a-zA-Z][\w-]*)/g)].map((match) => match[1]));
    const unused = [...classes].filter((name) => !component.includes(`styles.${name}`));
    expect(unused).toEqual([]);
  });

  it("declares only custom properties the module reads", () => {
    const declared = [...css.matchAll(/(--[\w-]+)\s*:/g)].map((match) => match[1]);
    expect(declared.filter((name) => !css.includes(`var(${name}`))).toEqual([]);
  });

  it("sizes only the trace link as a square, not every link in the actions cell", () => {
    expect(css).not.toMatch(/\.runTable td:last-child a\b/);
    expect(css).toMatch(/\.traceLink\s*\{[^}]*width: 29px/);
  });

  it("keeps every task-section font size at 11px or larger", () => {
    const sizes = [
      ...[...css.matchAll(/font-size:\s*([\d.]+)px/g)].map((match) => Number(match[1])),
      ...[...css.matchAll(/font:\s*(?:[^;]*?\s)?([\d.]+)px(?:\/[\d.]+)?\s+var\(--font-/g)].map((match) => Number(match[1])),
    ];
    expect(sizes.length).toBeGreaterThan(0);
    expect(Math.min(...sizes)).toBeGreaterThanOrEqual(11);
  });

  it("reads gate explanations at the 12.5px body size and keeps mono for measurements", () => {
    expect(css).toMatch(/\.gateFact span\s*\{[^}]*font: 12\.5px\/1\.4 var\(--font-sans\)/);
    expect(css).toMatch(/\.gateFact span\[data-measured\][^{]*\{[^}]*font-family: var\(--font-mono\)/);
  });

  it("aligns a criterion's outcome with the first line of its heading", () => {
    expect(css).toMatch(/\.reportCriteria > div\s*\{[^}]*align-items: baseline/);
  });

  it("keeps hover states and loading skeletons flat without hover lift or shimmer gradients", () => {
    expect(css).not.toMatch(/translateY\(/);
    expect(css).not.toMatch(/linear-gradient\(/);
  });
});
