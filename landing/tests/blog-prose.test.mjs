// Post prose links retain inline styling in built pages.
import assert from "node:assert/strict";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { buildSite, readAssets, readBuilt } from "./build-fixture.mjs";

const site = buildSite("sta-311-blog-prose");

/** Checks the dated figure and its inline link to the current homepage count. */
test("dates its benchmark figure and links the homepage count inline", () => {
  assert.equal(site.status, 0, site.log);
  const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
  assert.match(page, /258 open-source benchmarks as of Oct 30, 2026[^<]*The <a href="\/">homepage<\/a> shows the current benchmark count\./);
});

/** Checks that button rules exclude post-body links but still apply to site actions. */
test("button styles do not apply to post prose links", () => {
  assert.equal(site.status, 0, site.log);
  const { document } = parseHTML(readBuilt(site.out, "blog/evaluation-refinement-loops/index.html"));
  const link = [...document.querySelectorAll('.post .prose a[href="/"]')].find((a) => a.textContent === "homepage");
  assert.ok(link);
  link.classList.add("button");
  const action = document.querySelector(".header a.button");
  assert.ok(action);
  const policy = parseHTML(readBuilt(site.out, "security-policy/index.html")).document.querySelector(".post .prose a.button");
  assert.ok(policy);
  const css = readAssets(site.out, ".css");
  const selectors = [...css.matchAll(/(?:^|})([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, , body]) => /(?:background|color)\s*:\s*var\(--button(?:-fg|-hover)?\)/.test(body))
    .flatMap(([, rule]) => rule.split(",").map((selector) => selector.trim()))
    .filter((selector) => selector.includes(".button"))
    .map((selector) => selector.replace(/:hover|:focus-visible/g, ""));
  assert.ok(selectors.length, "the built CSS has button rules");
  assert.equal(selectors.some((selector) => link.matches(selector)), false, "post prose link receives button styles");
  assert.equal(selectors.some((selector) => action.matches(selector)), true, "header action lost button styles");
  assert.equal(selectors.some((selector) => policy.matches(selector)), true, "security policy action lost button styles");
});

