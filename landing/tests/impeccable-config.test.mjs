import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

test("a detector exception explains itself without naming the pull request that added it", /** Keeps one-time pull request facts out of the saved detector config. */ () => {
  const config = JSON.parse(readFileSync(new URL("../../.impeccable/config.json", import.meta.url), "utf8"));
  for (const entry of config.detector.ignoreValues) {
    assert.doesNotMatch(entry.reason, /\bPR\b/, `the ${entry.rule} exception reason names a pull request`);
  }
});
