// The terms page: built at /terms/ with its sections, and linked from the footer of every other page that has one.
import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { before, test } from "node:test";
import { buildSite, readBuilt } from "./build-fixture.mjs";

let site;
before(() => {
  site = buildSite("real-content");
  assert.equal(site.status, 0, site.log);
});

test("the terms page is built at /terms/ with its title and the sections it covers", () => {
  const html = readBuilt(site.out, "terms/index.html");
  assert.ok(html, "terms/index.html was not built");
  assert.match(html, /<h1>Terms of service<\/h1>/);
  for (const heading of ["Accounts and access", "Your content and model providers", "Fees", "Privacy", "Copyright complaints", "Dispute resolution", "Contact us"]) {
    assert.match(html, new RegExp(`<h2[^>]*>${heading}</h2>`), `no "${heading}" section`);
  }
});

test("every built page with a footer links to the terms page", () => {
  const pages = readdirSync(site.out, { recursive: true }).filter((file) => file.endsWith(".html"));
  const withFooter = pages.filter((file) => readBuilt(site.out, file).includes('class="footer"'));
  assert.ok(withFooter.length >= 4, `only ${withFooter.length} built pages have a footer`);
  for (const file of withFooter.filter((page) => page !== "terms/index.html")) {
    assert.match(readBuilt(site.out, file), /href="\/terms\/"/, `${file} footer does not link to /terms/`);
  }
});
