import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../src/styles/landing.css", import.meta.url), "utf8");

test("shared footer links keep the plain link style, not the site's button styling", /** Verifies no rule in the shared stylesheet gives footer links a button's colors. */ () => {
  const rules = [...css.matchAll(/([^{}@]+)\{([^{}]*)\}/g)].map(/** Splits one rule into its selectors and declarations. */ ([, selectors, body]) => ({ selectors: selectors.trim(), body }));
  assert.ok(rules.some(/** Finds the site's button rule. */ ({ selectors }) => /(^|,)\s*\.button\s*(,|$)/.test(selectors)), "the shared stylesheet has no button rule");
  const footerButtons = rules.filter(/** Keeps a rule that styles footer links with a button color. */ ({ selectors, body }) => /\.footer\s+a\b/.test(selectors) && /var\(--button/.test(body)).map(/** Names the rule by its selectors. */ ({ selectors }) => selectors);
  assert.deepEqual(footerButtons, [], "a rule gives footer links the button styling");
});
