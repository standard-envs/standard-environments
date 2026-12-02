import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";

const privacyPath = new URL("../src/pages/privacy.astro", import.meta.url);
const footerPages = [
  ["home", readFileSync(new URL("../src/pages/index.astro", import.meta.url), "utf8")],
  ["about", readFileSync(new URL("../src/pages/about.astro", import.meta.url), "utf8")],
  ["contact", readFileSync(new URL("../src/pages/contact.astro", import.meta.url), "utf8")],
  ["benchmarks", readFileSync(new URL("../src/pages/benchmarks/index.astro", import.meta.url), "utf8")],
  ["blog", readFileSync(new URL("../src/components/BlogFooter.astro", import.meta.url), "utf8")],
  ["security", readFileSync(new URL("../src/pages/security-policy.astro", import.meta.url), "utf8")],
  ["terms", readFileSync(new URL("../src/pages/terms.astro", import.meta.url), "utf8")],
];
const terms = readFileSync(new URL("../src/pages/terms.astro", import.meta.url), "utf8");
const css = readFileSync(new URL("../src/styles/landing.css", import.meta.url), "utf8");

test("privacy policy route, contact facts, and navigation are documented", /** Checks the policy route, verified form handling, and button-styled links. */ () => {
  assert.ok(existsSync(privacyPath), "privacy page route is missing");
  const privacy = readFileSync(privacyPath, "utf8");
  assert.match(privacy, /<h1>Privacy policy<\/h1>/);
  assert.match(privacy, /Standard Environments LLC/);
  assert.match(privacy, /Florida limited liability company/);
  assert.match(privacy, /name and email address/);
  assert.match(privacy, /organization/);
  assert.match(privacy, /request type/);
  assert.match(privacy, /message/);
  assert.match(privacy, /Cloudflare Turnstile/);
  assert.match(privacy, /request IP address/);
  assert.match(privacy, /Google Workspace/);
  assert.match(privacy, /CONTACT_EMAIL/);
  assert.match(privacy, /MAILING_ADDRESS/);
  assert.match(privacy, /does not store a copy/);
  assert.match(privacy, /Model calls on the hosted platform/);
  assert.match(privacy, /request as your client sent it, including system prompts and tool definitions/);
  assert.match(privacy, /response, token counts, cost, timings and status/);
  assert.match(privacy, /Turning recording off stops new call records after the gateway applies the change; records already stored remain/);
  assert.match(privacy, /Provider API keys and SE keys are not written into call records/);
  assert.match(terms, /<a\b(?=[^>]*href="\/privacy\/")(?=[^>]*class="button")[^>]*>privacy policy<\/a>/);
  for (const [name, source] of footerPages) {
    const footer = source.match(/<footer\b[^>]*>[\s\S]*?<\/footer>/)?.[0] ?? "";
    assert.match(footer, /<a\b(?=[^>]*href="\/privacy\/")(?=[^>]*class="button")[^>]*>Privacy<\/a>/, `${name} footer does not link to Privacy as a button`);
  }
  assert.match(css, /\.button,\s*\.footer a\s*\{[^}]*padding:\s*8px 14px[^}]*background:\s*var\(--button\)/s);
});
