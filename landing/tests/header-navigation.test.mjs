import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

/** Returns the quoted value of the *name* attribute in an anchor's attribute text, or undefined. */
function attributeValue(attributes, name) {
  return new RegExp(`(?:^|\\s)${name}="([^"]*)"`).exec(attributes)?.[1];
}

test("attribute lookup reads the attribute itself, not one that ends with its name", /** Pins the helper the header checks use against data-class and data-href lookalikes. */ () => {
  assert.equal(attributeValue(' data-class="button" href="/x"', "class"), undefined);
  assert.equal(attributeValue(' href="/x" data-href="/#access"', "href"), "/x");
  assert.equal(attributeValue(' class="header button" href="/#access"', "class"), "header button");
  assert.equal(attributeValue('class="button"', "class"), "button");
});

test("only the Create account header link has button styling", /** Keeps public header navigation plain except for its primary action. */ () => {
  const header = readFileSync(new URL("../src/components/Header.astro", import.meta.url), "utf8");
  const navigation = header.match(/<nav aria-label="Main navigation">([\s\S]*?)<\/nav>/)?.[1] ?? "";
  assert.ok(navigation, "main navigation was not found");

  const links = [...navigation.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)];
  const buttons = links.filter(/** Whether a link's class attribute lists button. */ ([, attributes]) => attributeValue(attributes, "class")?.split(/\s+/).includes("button") ?? false);
  // Review note: the header nav links (Header.astro) stay plain text links except Create account, the one button, which this
  // test pins by the constant it names, SIGN_UP_URL (the app's sign-up screen, landing/src/lib/brand.ts); the built page's
  // absolute URLs are checked in landing-build.test.mjs.
  assert.equal(buttons.length, 1, "main navigation should have one button-styled link");
  assert.match(buttons[0][0], /href=\{SIGN_UP_URL\}/, "the button-styled link should open the app's Create account screen");
  assert.match(buttons[0][2], /Create account/, "the button-styled link should be labeled Create account");
  assert.ok(
    links.some(/** Finds the plain Sign in link. */ ([, attributes, label]) => attributeValue(attributes, "class") === "signIn" && label.trim() === "Sign in"),
    "the header has no plain Sign in link",
  );
});
