// Number formatting shared by every chart and table in a post.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fixed, signed } from "../src/lib/csv.ts";

test("fixed rounds half away from zero at any magnitude", () => {
  assert.equal(fixed(0.425, 2), "0.43");
  assert.equal(fixed(10.075, 2), "10.08");
  assert.equal(fixed(1.005, 2), "1.01");
  assert.equal(fixed(-1.005, 2), "-1.01");
  assert.equal(fixed(4.6475, 3), "4.648");
  assert.equal(fixed(1e-7, 2), "0.00");
  assert.equal(fixed(0.18, 2), "0.18");
});

test("signed keeps the sign outside the rounding", () => {
  assert.equal(signed(0.0325, 3), "+0.033");
  assert.equal(signed(-0.0025, 3), "−0.003");
  assert.equal(signed(0, 3), "0.000");
});
