// Cell reading and the cost colour scale behind DataTable.
import assert from "node:assert/strict";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { cellValue, costScale, fitFrame, isDollarColumn, markEdges, visibleHeight, watchFrame } from "../src/lib/data-table.ts";

test("cellValue reads the article's cell formats and refuses prose that starts with a number", () => {
  assert.equal(cellValue("$1,433.78"), 1433.78);
  assert.equal(cellValue("0.45 (0.27–0.64)"), 0.45);
  assert.equal(cellValue("22:02"), 22 * 60 + 2);
  assert.equal(cellValue("20.5M"), 20.5e6);
  assert.equal(cellValue("96%"), 96);
  assert.equal(cellValue("-"), null);
  assert.equal(cellValue("2 files, 39 lines"), null);
  // Signed changes, as Part 3's before/after table prints them: a leading + or the Unicode minus.
  assert.equal(cellValue("+0.06 (−0.03 to +0.14)"), 0.06);
  assert.equal(cellValue("−0.05 (−0.18 to +0.09)"), -0.05);
  assert.equal(cellValue("−"), null);
});

test("isDollarColumn wants every cell a dollar amount or a dash", () => {
  assert.equal(isDollarColumn(["$1.89", "$41.42", "-"]), true);
  assert.equal(isDollarColumn(["$1.89", "0.45"]), false);
  assert.equal(isDollarColumn(["-", "-"]), false);
});

test("costScale pivots on the median: cheapest is full green, dearest full red, the median plain", () => {
  const [cheap, low, even, high, dear] = costScale([0.1, 0.5, 1, 2, 10]);
  assert.deepEqual(cheap, { side: "good", strength: 1 });
  assert.deepEqual(even, { side: "even", strength: 0 });
  assert.deepEqual(dear, { side: "bad", strength: 1 });
  assert.equal(low.side, "good");
  assert.equal(high.side, "bad");
  assert.ok(Math.abs(low.strength - Math.log10(2)) < 1e-12, "half the median is log10(2) of the way to a tenth");
  assert.ok(Math.abs(high.strength - Math.log10(2)) < 1e-12, "a ratio counts the same above as below");
});

test("costScale takes an even column's median between its two middle amounts, and counts $0 as the cheapest", () => {
  const marks = costScale([0, 1, 4, 16]);
  assert.deepEqual(marks[0], { side: "good", strength: 1 });
  assert.equal(marks[1].side, "good");
  assert.equal(marks[2].side, "bad");
  assert.deepEqual(marks[3], { side: "bad", strength: 1 });
  assert.ok(!marks.some((m) => m.side === "even"), "no amount sits on an even column's median");
});

test("costScale leaves dashes unmarked and a column without two positive amounts uncoloured", () => {
  assert.equal(costScale([1, null, 10])[1], null);
  assert.deepEqual(costScale([0, 5, null]), [null, null, null]);
});

test("visibleHeight shows the header and the first rows, and nothing caps a table that already fits", () => {
  assert.equal(visibleHeight(40, [30, 30, 50, 30], 3), 40 + 30 + 30 + 50);
  assert.equal(visibleHeight(40, [30, 30, 30], 3), null);
  assert.equal(visibleHeight(40, [], 10), null);
});

test("visibleHeight adds the height a horizontal scrollbar takes from the frame, so the last row is not cut off", () => {
  assert.equal(visibleHeight(40, [30, 30, 50, 30], 3, 15), 40 + 30 + 30 + 50 + 15);
  assert.equal(visibleHeight(40, [30, 30, 30], 3, 15), null);
});

/** A frame around a three-row table with laid-out sizes, counting how often a row's height is read. */
function frameDom({ scrollWidth = 600, clientWidth = 600, scrollHeight = 120, clientHeight = 120 } = {}) {
  const { document } = parseHTML('<div><div class="tableWrap" tabindex="0"><table><thead><tr><th>N</th></tr></thead><tbody><tr><td>1</td></tr><tr><td>2</td></tr><tr><td>3</td></tr></tbody></table></div></div>');
  const frame = document.querySelector(".tableWrap");
  const sizes = { scrollWidth, clientWidth, scrollHeight, clientHeight, offsetHeight: clientHeight + 2, scrollTop: 0, scrollLeft: 0 };
  for (const [name, value] of Object.entries(sizes)) Object.defineProperty(frame, name, { value, writable: true });
  const reads = { rows: 0 };
  for (const row of frame.querySelectorAll("tr")) Object.defineProperty(row, "offsetHeight", { get: () => (reads.rows++, 30) });
  return { frame, reads };
}

test("fitFrame measures no rows for a frame it never caps", () => {
  const { frame, reads } = frameDom();
  fitFrame(frame, 0);
  assert.equal(reads.rows, 0, "a page of 500 tasks would read every row twice for nothing");
  assert.equal(frame.style.maxHeight, "");
});

test("markEdges keeps a frame a tab stop only while it hides rows or columns", () => {
  const still = frameDom().frame;
  markEdges(still);
  assert.equal(still.hasAttribute("tabindex"), false, "a frame with nothing to scroll is not a tab stop");
  const wide = frameDom({ scrollWidth: 900 }).frame;
  markEdges(wide);
  assert.equal(wide.getAttribute("tabindex"), "0");
  const tall = frameDom({ scrollHeight: 400 }).frame;
  markEdges(tall);
  assert.equal(tall.getAttribute("tabindex"), "0");
});

test("markEdges marks a capped frame's end only once its last row is in view, so the bottom fade goes at the end", () => {
  const { frame } = frameDom({ scrollHeight: 400 });
  markEdges(frame);
  assert.equal(frame.classList.contains("atEnd"), false, "rows still sit below, so the fade stays");
  frame.scrollTop = 279;
  markEdges(frame);
  assert.equal(frame.classList.contains("atEnd"), true, "1px short of the end counts as the end, for subpixel scroll positions");
  frame.scrollTop = 200;
  markEdges(frame);
  assert.equal(frame.classList.contains("atEnd"), false, "scrolling back up brings the fade back");
});

test("watchFrame refits once, a frame after the resizes, so a refit never resizes a target inside its own callback", t => {
  const callbacks = [], targets = [], frames = [];
  // Node has neither, so they are set for this test and removed after it.
  Object.assign(globalThis, {
    ResizeObserver: class { constructor(callback) { callbacks.push(callback); } observe(target) { targets.push(target); } },
    requestAnimationFrame: callback => frames.push(callback),
  });
  t.after(() => { delete globalThis.ResizeObserver; delete globalThis.requestAnimationFrame; });
  let fits = 0;
  watchFrame(() => fits++, "table", "frame");
  assert.deepEqual(targets, ["table", "frame"]);
  callbacks[0]();
  callbacks[0]();
  assert.equal(fits, 0, "nothing refits inside the observer's callback");
  assert.equal(frames.length, 1, "two resizes in one frame schedule one refit");
  frames.shift()();
  assert.equal(fits, 1);
  callbacks[0]();
  assert.equal(frames.length, 1, "a later resize schedules again");
});
