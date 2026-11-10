import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";

import { expect, it } from "vitest";

const SRC = "src";
const FRAME_HEIGHTS = ["h-full", "h-screen", "min-h-0"];
const STRINGS = /"([^"\n]*)"|`([^`\n]*)`/g;

/** List every non-test TSX module under web/src. */
function modules(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap(/** Recurse into folders and keep component modules. */ (entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return modules(path);
    return entry.name.endsWith(".tsx") && !entry.name.includes(".test") ? [path] : [];
  });
}

/** Name each line whose class string gives a full-height layout frame `overflow-hidden`. */
function hiddenFrames(): string[] {
  return modules(SRC).flatMap(/** Scan one module line by line. */ (path) => readFileSync(path, "utf8").split("\n").flatMap(/** Flag a line holding a hidden frame. */ (line, index) => {
    const frame = Array.from(line.matchAll(STRINGS)).some(/** Check one string literal's class tokens. */ (match) => {
      const classes = new Set((match[1] ?? match[2] ?? "").split(/\s+/));
      return classes.has("overflow-hidden") && FRAME_HEIGHTS.some(/** Spot a frame height token. */ (height) => classes.has(height));
    });
    return frame ? [`${relative(SRC, path)}:${index + 1}`] : [];
  }));
}

// Chrome's scrollIntoView and focus scroll overflow-hidden boxes, so an overflowing frame
// scrolls its header off screen. An overflow-clip box cannot be scrolled at all.
it("clips full-height layout frames so a reveal cannot scroll their headers away", () => {
  expect(hiddenFrames()).toEqual([]);
});
