import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const pages = join(dirname(fileURLToPath(import.meta.url)), "../src/pages");

/** The paragraph tags of one legal page. */
function paragraphs(source) {
  return [...source.matchAll(/<p\b[^>]*>[\s\S]*?<\/p>/g)].map(
    /** The whole paragraph tag. */ (match) => match[0],
  );
}

/** The class tokens on one tag, or none when it has no class. */
function classTokens(tag) {
  const found = tag.match(/\bclass="([^"]*)"/);
  return found === null ? [] : found[1].split(/\s+/);
}

// Review note (STA-354), shown invalid: the scan is source paragraphs.
// privacy.astro joins when that file exists. Headings stay outside it.
test("a legal paragraph is not a button and does not name Harbor or a vendor", /** A legal paragraph is plain text and names neither Harbor nor a vendor. */ () => {
  const names = ["terms.astro", "security-policy.astro", "privacy.astro"].filter(
    /** Keeps a legal page that exists in this checkout. */ (name) =>
      existsSync(join(pages, name)),
  );
  assert.ok(names.includes("terms.astro"));
  for (const name of names) {
    for (const paragraph of paragraphs(readFileSync(join(pages, name), "utf8"))) {
      for (const [tag] of paragraph.matchAll(/<[A-Za-z][^>]*>/g)) {
        assert.equal(classTokens(tag).includes("button"), false, `${name} styles a sentence link as a button`);
      }
      assert.equal(/\bharbor\b/i.test(paragraph), false, `${name} names Harbor`);
      assert.equal(/\bvendor\b/i.test(paragraph), false, `${name} names a vendor`);
    }
  }
});
