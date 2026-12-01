import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const css = readFileSync(new URL("../src/styles/landing.css", import.meta.url), "utf8");

test("shared footer links use the site's button styling", /** Verifies shared footer links use the site-wide button treatment. */ () => {
  const buttonRule = css.match(/\.button,\s*\.footer a\s*\{([^}]*)\}/s)?.[1] ?? "";
  assert.ok(buttonRule, "shared footer links are not grouped with site buttons");
  assert.match(buttonRule, /display:\s*inline-block/);
  assert.match(buttonRule, /padding:\s*8px 14px/);
  assert.match(buttonRule, /border-radius:\s*8px/);
  assert.match(buttonRule, /background:\s*var\(--button\)/);
  assert.match(buttonRule, /color:\s*var\(--button-fg\)/);
  assert.match(buttonRule, /font-weight:\s*650/);
  assert.match(css, /\.button:hover,\s*\.button:focus-visible,\s*\.footer a:hover,\s*\.footer a:focus-visible\s*\{[^}]*background:\s*var\(--button-hover\)/s);
});
