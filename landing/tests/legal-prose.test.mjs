import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const pages = join(dirname(fileURLToPath(import.meta.url)), "../src/pages");

/** The paragraph tags of one legal page. */
function paragraphs(source) {
  return [...source.matchAll(/<p\b[^>]*>[\s\S]*?<\/p>/g)].map((match) => match[0]);
}

test("a legal paragraph is not a button and does not name Harbor or a vendor", () => {
  const names = ["terms.astro", "security-policy.astro", "privacy.astro"].filter((name) =>
    existsSync(join(pages, name)),
  );
  assert.ok(names.includes("terms.astro"));
  for (const name of names) {
    for (const paragraph of paragraphs(readFileSync(join(pages, name), "utf8"))) {
      assert.equal(paragraph.includes('class="button"'), false, `${name} styles a sentence link as a button`);
      assert.equal(/\bharbor\b/i.test(paragraph), false, `${name} names Harbor`);
      assert.equal(/\bvendor\b/i.test(paragraph), false, `${name} names a vendor`);
    }
  }
});
