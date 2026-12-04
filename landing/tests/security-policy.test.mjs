import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { before, test } from "node:test";
import { buildSite, readAssets, readBuilt } from "./build-fixture.mjs";

let site;

/** Whether *anchor* carries *token* in its class attribute. */
function hasClass(anchor, token) {
  const found = anchor.match(/\bclass="([^"]*)"/);
  return found !== null && found[1].split(/\s+/).includes(token);
}

before(/** Builds the public site once for the policy checks. */ () => {
  site = buildSite("security-policy");
  assert.equal(site.status, 0, site.log);
});

test("the privacy policy renders its disclosures at /privacy/", /** Checks policy copy in Astro's generated HTML, not just its source. */ () => {
  const html = readBuilt(site.out, "privacy/index.html");
  assert.ok(html, "privacy/index.html was not built");
  const mainNavigation = html.match(/<nav\b(?=[^>]*aria-label="Main navigation")[^>]*>[\s\S]*?<\/nav>/)?.[0] ?? "";
  assert.ok(mainNavigation, "main navigation was not built");
  const anchors = [...mainNavigation.matchAll(/<a\b[^>]*>/g)];
  assert.ok(anchors.length > 0, "main navigation has no links");
  for (const [anchor] of anchors) {
    assert.ok(/class="button"/.test(anchor), "main navigation links are not visibly styled as buttons");
  }
  assert.match(html, /<h1[^>]*>Privacy policy<\/h1>/);
  for (const detail of [
    "The service records evaluation runs and their outputs so it can analyze your evaluations and show you their results",
    "when account recording is enabled we also record requests and prompts sent through the gateway and the model responses it returns; when disabled, we write no new gateway call records",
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
    "A provider receives only information you route to it",
    "For a repository evaluation, you specify the folder to send us",
    "We keep only the evaluation files from that folder",
    "we keep no other contents from your repository",
    "We have not set a retention period for information the service records",
  ]) {
    assert.ok(html.includes(detail), `rendered privacy page is missing: ${detail}`);
  }
});

test("the active main-navigation button keeps its contrast-safe foreground", /** Checks the compiled active-link rule uses the foreground paired with button backgrounds in both themes. */ () => {
  const css = readAssets(site.out, ".css");
  const activeRule = css.match(/\.header nav a\[aria-current=(?:"page"|page)\]\{([^}]*)\}/)?.[1] ?? "";
  assert.match(activeRule, /color:var\(--button-fg\)/, "the active link does not use its button's foreground token");
});

test("the header has no styles for its removed sign-in variant", /** Checks the old divider variant is gone from the public stylesheet. */ () => {
  const css = readAssets(site.out, ".css");
  const staleSelectors = css.match(/\.signIn\b/g) ?? [];
  assert.equal(staleSelectors.length, 0, "the public stylesheet still contains unused sign-in selectors");
});

test("the main navigation can wrap before its button labels are compressed", /** Checks the public stylesheet lets the header wrap before buttons crowd each other. */ () => {
  const css = readAssets(site.out, ".css");
  const navRule = css.match(/@media \(width<=1150px\)\{[^{}]*\.header nav\{([^}]*)\}/)?.[1] ?? "";
  assert.match(navRule, /flex-wrap:wrap/, "the tablet header lets button labels crowd instead of wrapping");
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
