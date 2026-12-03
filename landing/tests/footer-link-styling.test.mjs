import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../src/styles/landing.css", import.meta.url), "utf8");

test("shared footer links keep the plain link style, not the site's button styling", /** Verifies no rule in the shared stylesheet gives a footer link a button's box or colors. */ () => {
  const rules = [...css.matchAll(/([^{}@]+)\{([^{}]*)\}/g)].map(/** Splits one rule into its selectors and declarations. */ ([, selectors, body]) => ({ selectors: selectors.split(",").map(/** Trims one selector. */ (selector) => selector.trim()), body }));
  assert.ok(rules.some(/** Finds the site's button rule. */ ({ selectors }) => selectors.includes(".button")), "the shared stylesheet has no button rule");
  const footerLink = /** Tells whether a selector reaches an `a` inside the footer, named by its element, class or nav label. */ (selector) => /(^|[\s>+~])footer(?![\w-])|\.footer\b|aria-label=["']?Footer\b/.test(selector) && /(^|[\s>+~])a(?![\w-])/.test(selector);
  const buttonBox = /var\(--button|\b(background(-color)?|padding|border-radius)\s*:/;
  const footerButtons = rules.filter(/** Keeps a rule that gives a footer link a button's box or colors. */ ({ selectors, body }) => selectors.some(footerLink) && buttonBox.test(body)).map(/** Names the rule by its selectors. */ ({ selectors }) => selectors.join(", "));
  assert.deepEqual(footerButtons, [], "a rule gives footer links the button styling");
});
