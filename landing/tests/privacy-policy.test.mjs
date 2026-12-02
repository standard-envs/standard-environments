import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";

const privacyPath = new URL("../src/pages/privacy.astro", import.meta.url);
const terms = readFileSync(new URL("../src/pages/terms.astro", import.meta.url), "utf8");
const siteFooter = readFileSync(new URL("../src/components/SiteFooter.astro", import.meta.url), "utf8");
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
  assert.match(siteFooter, /\{ label: "Privacy", href: "\/privacy\/" \}/);
  assert.match(siteFooter, /<a class="button" href=\{href\}>/);
  assert.match(css, /\.button,\s*\.footer a\s*\{[^}]*padding:\s*8px 14px[^}]*background:\s*var\(--button\)/s);
});
