import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

test("only the early-access header link has button styling", /** Keeps public header navigation plain except for its primary action. */ () => {
  const header = readFileSync(new URL("../src/components/Header.astro", import.meta.url), "utf8");
  const navigation = header.match(/<nav aria-label="Main navigation">([\s\S]*?)<\/nav>/)?.[1] ?? "";
  assert.ok(navigation, "main navigation was not found");

  const links = [...navigation.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)];
  const buttons = links.filter(([, attributes]) => /\bclass="[^"]*\bbutton\b[^"]*"/.test(attributes));
  assert.equal(buttons.length, 1, "main navigation should have one button-styled link");
  assert.match(buttons[0][1], /href="\/#access"/, "the button-styled link should open early access");
  assert.match(buttons[0][2], /Get early access/, "the button-styled link should be labeled Get early access");
});
