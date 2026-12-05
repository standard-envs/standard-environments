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

test("only the early-access header link has button styling", /** Keeps public header navigation plain except for its primary action. */ () => {
  const header = readFileSync(new URL("../src/components/Header.astro", import.meta.url), "utf8");
  const navigation = header.match(/<nav aria-label="Main navigation">([\s\S]*?)<\/nav>/)?.[1] ?? "";
  assert.ok(navigation, "main navigation was not found");

  const links = [...navigation.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)];
  const buttons = links.filter(/** Whether a link's class attribute lists button. */ ([, attributes]) => attributeValue(attributes, "class")?.split(/\s+/).includes("button") ?? false);
  // Review note (PR 3170, finding shown invalid): CLAUDE.md UI rule 1 keeps the header nav links
  // (Header.astro) plain text links except Get early access, the one button, which this test pins.
  assert.equal(buttons.length, 1, "main navigation should have one button-styled link");
  assert.equal(attributeValue(buttons[0][1], "href"), "/#access", "the button-styled link should open early access");
  assert.match(buttons[0][2], /Get early access/, "the button-styled link should be labeled Get early access");
});
