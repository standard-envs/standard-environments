// Cell reading and the cost colour scale behind DataTable.
import assert from "node:assert/strict";
import { test } from "node:test";
import { cellValue, costScale, isDollarColumn, visibleHeight } from "../src/lib/data-table.ts";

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
