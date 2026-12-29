import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { before, test } from "node:test";
import { workerVars } from "../src/lib/site-config.ts";
import { buildSite, readBuilt } from "./build-fixture.mjs";

let site;

/** Whether *anchor* carries *token* in its class attribute. */
function hasClass(anchor, token) {
  const found = anchor.match(/\bclass="([^"]*)"/);
  return found !== null && found[1].split(/\s+/).includes(token);
}

before(/** Builds the public site once for the policy checks. */ () => {
  site = buildSite("security-policy", null, { PUBLIC_GTM_ID: "" });
  assert.equal(site.status, 0, site.log);
});

// Review note (PR 3170, finding shown invalid): these sentences repeat privacy-policy.test.mjs on
// purpose, since only the build shows what Astro renders from them (a stray brace in text changes
// the output). The build is this file's shared `before`; this test itself takes about a millisecond.
test("the privacy policy renders its disclosures at /privacy/", /** Checks policy copy in Astro's generated HTML, not just its source. */ () => {
  const html = readBuilt(site.out, "privacy/index.html");
  assert.ok(html, "privacy/index.html was not built");
  assert.match(html, /<h1[^>]*>Privacy policy<\/h1>/);
  for (const detail of [
    "The service records evaluation runs and their outputs so it can analyze your evaluations and show you their results",
    "when account recording is enabled we also record requests and prompts sent through the gateway and the model responses it returns; when disabled, we write no new gateway call records from the first call after the gateway has the change",
    "the service receives an account identifier from your identity provider and stores it to recognize your account",
    "It also stores your email address when provided for account display",
    "Your profile can store your name, GitHub username, LinkedIn URL and website address when you provide them",
    "By using Standard Environments, you agree to this data handling",
    "If you are not comfortable with this data handling, please do not use the service",
    "Cloudflare Turnstile",
    "your request IP address",
    "Google Workspace",
    "The contact form asks for your name, email address, request type and message",
    "Organization is optional",
    "The contact form does not store a separate copy",
    "We do not choose a model provider for you or send information to one on our own",
    "bring your own key",
    "When you save a provider key, the service receives it and keeps it in its secret store, with only a reference to it in the database, and uses it to call that provider for your runs and gateway requests",
    "A provider receives only information you route to it",
    "For a repository evaluation, you specify the folder to send us",
    "We keep only the evaluation files from that folder",
    "we keep no other contents from your repository",
    "We have not set a retention period for other information the service records",
    "Gateway call records are kept for 30 days",
    "Account recording is on by default",
    "your account identifier, the key, job or trial the call belongs to, and the model and provider",
    "its error code, class and message",
    "Records deleted after 30 days or on request stay restorable for seven days, then are permanently removed",
    "deleting your account also requests their removal",
    "an administrator can analyze any run they can read, including another member's, with their own provider key",
    "the settings your manifest gives the import, with the repository's name and commit",
    "The service logs each API request's route, status and timings, with your account identifier when the request is authenticated",
    "Gateway call records and usage logs are kept for 30 days",
    "Anyone can post a comment on a published blog post without signing in",
    "a keyed hash of your IP address, not the address itself, with a count",
    "a later comment from the same visitor renews the entry instead of removing it",
  ]) {
    assert.ok(html.includes(detail), `rendered privacy page is missing: ${detail}`);
  }
  for (const heading of ["Gateway call records", "Model providers", "Repository evaluations", "Usage logs", "Blog comments", "Retention"]) {
    assert.match(html, new RegExp(`<h2[^>]*>${heading}<\\/h2>`), `rendered privacy page has no "${heading}" section`);
  }
  const email = workerVars().CONTACT_TO;
  const address = readFileSync(new URL("../src/lib/brand.ts", import.meta.url), "utf8").match(/export const MAILING_ADDRESS = "([^"]+)";/)?.[1];
  assert.ok(address, "brand.ts does not define MAILING_ADDRESS");
  const contact = html.match(/<h2[^>]*>Contact us<\/h2>([\s\S]*?)<\/div>/)?.[1] ?? "";
  assert.ok(contact.includes(`<a href="mailto:${email}">${email}</a>`), "Contact us has no mailto link to the configured address");
  assert.ok(contact.includes(address), "Contact us does not show the mailing address");
});

/** Check an empty setting omits both controls in the rendered public page. */
test("an unconfigured build omits optional analytics controls", () => {
  const html = readBuilt(site.out, "privacy/index.html");
  assert.ok(html, "privacy/index.html was not built");
  assert.doesNotMatch(html, /data-analytics-(?:consent|choices)=/);
  assert.doesNotMatch(html, /\bdata-analytics-choices(?:\s|>)/);
});

test("the security policy is built at /security-policy/ with its sections and report address", /** Checks the public policy route and its navigation targets. */ () => {
  const html = readBuilt(site.out, "security-policy/index.html");
  assert.ok(html, "security-policy/index.html was not built");
  const policyStyles = [...html.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/g)].map(/** Returns the CSS from each inline style block. */ ([, rules]) => rules).join("\n");
  assert.match(html, /<h1[^>]*>Security policy<\/h1>/);
  const toc = html.match(/<nav\b[^>]*aria-labelledby="policy-toc-heading"[^>]*>[\s\S]*?<\/nav>/)?.[0] ?? "";
  assert.ok(toc, "security policy table of contents was not built");
  for (const [anchor] of toc.matchAll(/<a\b[^>]*>/g)) {
    assert.ok(hasClass(anchor, "button"), "table of contents links are not visibly styled as buttons");
  }
  const prose = html.match(/<div class="prose"[^>]*>[\s\S]*?<\/div>/)?.[0] ?? "";
  assert.ok(prose, "security policy body was not built");
  let hasReportLink = false;
  let hasContactLink = false;
  for (const [anchor] of prose.matchAll(/<a\b[^>]*>/g)) {
    assert.equal(hasClass(anchor, "button"), false, "a policy paragraph styles a link as a button");
    hasReportLink ||= /href="mailto:info@standardenvs\.com"/.test(anchor);
    hasContactLink ||= /href="\/contact\/"/.test(anchor);
  }
  assert.ok(hasReportLink, "policy body has no reporting email link");
  assert.ok(hasContactLink, "policy body has no general contact link");
  assert.match(html, /<link\b[^>]*rel="stylesheet"/, "policy page does not load the shared stylesheet");
  const sheetHrefs = [...html.matchAll(/<link\b(?=[^>]*rel="stylesheet")[^>]*\bhref="([^"]+)"/g)].map(/** Returns the href of each stylesheet this policy page links. */ ([, href]) => href);
  const sharedStyles = sheetHrefs.map(/** Reads one stylesheet this policy page links from the built output. */ (href) => readBuilt(site.out, href.replace(/^\//, "")) ?? "").join("\n");
  assert.ok(sharedStyles.includes(".prose a.button"), "the stylesheets this policy page links carry no body button rule");
  assert.match(sharedStyles, /\.prose a\.button:not\(:where\(\.blogPost\s+\.prose\s+a\)\)\{[^}]*color:var\(--button-fg\)[^}]*text-decoration:none\}/);
  assert.match(sharedStyles, /\.prose a\.button:not\(:where\(\.blogPost\s+\.prose\s+a\)\):hover,[^{}]*:focus-visible\{[^}]*background:var\(--button-hover\)[^}]*color:var\(--button-fg\)[^}]*text-decoration:none\}/);
  assert.doesNotMatch(policyStyles, /\.footer\[data-astro-cid-[\w-]+\]\s+a\[data-astro-cid-[\w-]+\]\.button\{[^}]*text-decoration:none\}/);
  const footer = html.match(/<footer\b[^>]*>[\s\S]*?<\/footer>/)?.[0] ?? "";
  assert.ok(footer, "security policy footer was not built");
  let hasAboutLink = false;
  let hasFooterContactLink = false;
  for (const [anchor] of footer.matchAll(/<a\b[^>]*>/g)) {
    assert.doesNotMatch(anchor, /class="[^"]*\bbutton\b/, "policy footer links are styled as buttons");
    hasAboutLink ||= /href="\/about\/"/.test(anchor);
    hasFooterContactLink ||= /href="\/contact\/"/.test(anchor);
  }
  assert.ok(hasAboutLink, "policy footer has no About link");
  assert.ok(hasFooterContactLink, "policy footer has no Contact link");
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
  assert.match(html, /saved credential values/);
  assert.match(html, /recognized token patterns/);
  assert.match(html, /Standard trial log and artifact routes use the run's credential filter/);
  assert.match(html, /if that filter cannot be built, those routes refuse the output/);
  assert.match(html, /Human-review documents use the same filter when available, but can fall back to pattern-based scrubbing/);
  assert.match(html, /an opaque saved credential may remain in those documents/);
  assert.match(html, /cannot identify every transformed or otherwise unknown secret/);
  assert.doesNotMatch(html, /affected material is withheld/);
  assert.doesNotMatch(html, /safe[- ]harbor/i);
});

test("every built public footer outside the legal pages links to the security policy", /** Keeps the policy reachable from public pages without self-linking legal pages. */ () => {
  const pages = [];
  for (const file of readdirSync(site.out, { recursive: true })) {
    if (file.endsWith(".html")) pages.push(file);
  }
  const footers = [];
  for (const file of pages) {
    if (/<footer\b/.test(readBuilt(site.out, file))) footers.push(file);
  }
  assert.ok(footers.length >= 4, `only ${footers.length} built pages have a footer`);
  const legalPages = new Set(["terms/index.html", "security-policy/index.html"]);
  for (const file of footers) {
    if (legalPages.has(file)) continue;
    const footer = readBuilt(site.out, file).match(/<footer\b[^>]*>[\s\S]*?<\/footer>/)?.[0] ?? "";
    assert.ok(/href="\/security-policy\/"/.test(footer), `${file} footer does not link to /security-policy/`);
  }
});
