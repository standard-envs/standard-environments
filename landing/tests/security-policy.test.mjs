import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { before, test } from "node:test";
import { buildSite, readBuilt } from "./build-fixture.mjs";

let site;
before(/** Builds the public site once for the policy checks. */ () => {
  site = buildSite("security-policy");
  assert.equal(site.status, 0, site.log);
});

test("the security policy is built at /security-policy/ with its sections and report address", /** Checks the public policy route and its navigation targets. */ () => {
  const html = readBuilt(site.out, "security-policy/index.html");
  assert.ok(html, "security-policy/index.html was not built");
  assert.match(html, /<h1[^>]*>Security policy<\/h1>/);
  const toc = html.match(/<nav\b[^>]*aria-labelledby="policy-toc-heading"[^>]*>[\s\S]*?<\/nav>/)?.[0] ?? "";
  assert.ok(toc, "security policy table of contents was not built");
  assert.ok([...toc.matchAll(/<a\b[^>]*>/g)].every(([anchor]) => /class="button"/.test(anchor)), "table of contents links are not visibly styled as buttons");
  const prose = html.match(/<div class="prose"[^>]*>[\s\S]*?<\/div>/)?.[0] ?? "";
  assert.ok(prose, "security policy body was not built");
  const contentLinks = [...prose.matchAll(/<a\b[^>]*>/g)].map(([anchor]) => anchor);
  assert.ok(contentLinks.some(anchor => /href="mailto:info@standardenvs\.com"/.test(anchor)), "policy body has no reporting email link");
  assert.ok(contentLinks.some(anchor => /href="\/contact\/"/.test(anchor)), "policy body has no general contact link");
  assert.ok(contentLinks.every(anchor => /class="button"/.test(anchor)), "policy body links are not visibly styled as buttons");
  for (const [id, heading] of [
    ["introduction", "Introduction"],
    ["reporting", "Reporting a security issue"],
    ["research", "Research boundaries"],
    ["practices", "Security practices"],
    ["responsibilities", "Your responsibilities"],
    ["updates", "Policy updates"],
    ["contact", "Contact"],
  ]) {
    assert.match(html, new RegExp(`<h2[^>]*id="${id}"[^>]*>${heading}<\\/h2>`), `missing "${heading}" section`);
    assert.match(toc, new RegExp(`href="#${id}"`), `no table of contents link to "${heading}" section`);
  }
  assert.match(html, /mailto:info@standardenvs\.com/);
  assert.match(html, /AES-GCM/);
  assert.match(html, /Cloud KMS/);
  assert.match(html, /credential values saved on the account/);
  assert.match(html, /recognized token patterns/);
  assert.match(html, /cannot identify every transformed or otherwise unknown secret/);
  assert.doesNotMatch(html, /affected material is withheld/);
  assert.doesNotMatch(html, /safe[- ]harbor/i);
});

test("every built public footer outside the legal pages links to the security policy", /** Keeps the policy reachable from public pages without self-linking legal pages. */ () => {
  const pages = readdirSync(site.out, { recursive: true }).filter(file => file.endsWith(".html"));
  const footers = pages.filter(file => /<footer\b/.test(readBuilt(site.out, file)));
  assert.ok(footers.length >= 4, `only ${footers.length} built pages have a footer`);
  const legalPages = new Set(["terms/index.html", "security-policy/index.html"]);
  for (const file of footers.filter(page => !legalPages.has(page))) {
    const footer = readBuilt(site.out, file).match(/<footer\b[^>]*>[\s\S]*?<\/footer>/)?.[0] ?? "";
    assert.ok(/href="\/security-policy\/"/.test(footer), `${file} footer does not link to /security-policy/`);
  }
});
