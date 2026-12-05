import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const NAMES_PULL_REQUEST = /\b(?:PR|pull requests?)\b/i;

test("a detector exception explains itself without naming the pull request that added it", /** Keeps one-time pull request facts out of the saved detector config. */ () => {
  const config = JSON.parse(readFileSync(new URL("../../.impeccable/config.json", import.meta.url), "utf8"));
  for (const entry of config.detector.ignoreValues) {
    assert.doesNotMatch(entry.reason, NAMES_PULL_REQUEST, `the ${entry.rule} exception reason names a pull request`);
  }
});

test("the pull request pattern flags the abbreviation and the spelled-out phrase", /** Stops the guard above passing a reason that writes the phrase out. */ () => {
  for (const reason of ["Added in PR 3170.", "Added in pull request #123.", "See Pull Requests 12 and 13."]) {
    assert.match(reason, NAMES_PULL_REQUEST, `the pattern misses: ${reason}`);
  }
});
