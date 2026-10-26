// The landing page, 404 page and shared assets survive the move into Astro.
// Test and hook callbacks (test, before) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { before, test } from "node:test";
import { buildSite, readBuilt } from "./build-fixture.mjs";

let site;
before(() => {
  site = buildSite("real-content");
  assert.equal(site.status, 0, site.log);
});

test("the landing page keeps its hero, both paths, the loop and sign-in", () => {
  const html = readBuilt(site.out, "index.html");
  assert.ok(html, "index.html was not built");
  assert.match(html, /Build agentic workflows\.<br\s*\/?>Keep evaluations current\./);
  assert.match(html, /id="community"/);
  assert.match(html, /id="workflow"/);
  assert.match(html, /Evaluate\. Analyze\. Improve\. Repeat\./);
  assert.match(html, /href="https:\/\/dev\.general-environments\.ai\/auth\/sign-in"/);
  assert.match(html, /<meta property="og:image" content="https:\/\/general-environments\.ai\/assets\/og-image\.png"/);
});

test("the 404 page exists and links home", () => {
  const html = readBuilt(site.out, "404.html");
  assert.ok(html, "404.html was not built");
  assert.match(html, /href="\/"/);
});

test("the 404 page names no canonical URL and asks not to be indexed", () => {
  const html = readBuilt(site.out, "404.html");
  assert.doesNotMatch(html, /rel="canonical"/);
  assert.match(html, /<meta name="robots" content="noindex"/);
});

test("the share image, favicon and landscape ship with the site", () => {
  for (const path of ["assets/og-image.png", "favicon.svg", "assets/evaluation-landscape.webp"]) {
    assert.ok(readBuilt(site.out, path) !== null, `${path} missing`);
  }
});

test("the tab icon is generated from the app's brand mark, geometry included", async () => {
  const { MARK, faviconSvg } = await import("../scripts/brand-favicon.mjs");
  const mark = readFileSync(MARK, "utf8");
  assert.equal(readBuilt(site.out, "favicon.svg"), faviconSvg(mark), "favicon.svg is stale: run node landing/scripts/brand-favicon.mjs");
  for (const [from, to] of [
    [/strokeWidth=\{[\d.]+\}/, "strokeWidth={9}"],
    [/width=\{size \* [\d.]+\}/, "width={size * 0.5}"],
    [/borderRadius: size \* [\d.]+/, "borderRadius: size * 0.1"],
    [/size \/ [\d.]+\}px/, "size / 8}px"],
  ]) assert.notEqual(faviconSvg(mark.replace(from, to)), faviconSvg(mark), `the favicon ignores ${from}`);
});

test("without JavaScript the contact form posts to the endpoint, never into the URL", () => {
  const html = readBuilt(site.out, "contact/index.html");
  assert.match(html, /<form class="contactForm"[^>]* method="post" action="\/api\/contact"/);
});
