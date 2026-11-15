// The landing page, 404 page and shared assets survive the move into Astro.
// Test and hook callbacks (test, before) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { before, test } from "node:test";
import { fillCounts } from "../worker/counts.ts";
import { buildSite, readAssets, readBuilt } from "./build-fixture.mjs";

let site;
before(() => {
  site = buildSite("real-content");
  assert.equal(site.status, 0, site.log);
});

test("the landing page keeps its hero, the problem, how it works, early access and sign-in", () => {
  const html = readBuilt(site.out, "index.html");
  assert.ok(html, "index.html was not built");
  assert.match(html, /Evaluate and refine agentic workflows for any business outcome\./);
  assert.match(html, /id="problem"/);
  assert.match(html, /id="how"/);
  assert.match(html, /id="access"/);
  assert.match(html, /<input type="hidden" name="type" value="access"/, "the early-access form does not fix its request type");
  assert.doesNotMatch(html, /Coming soon/);
  assert.match(html, /href="https:\/\/dev\.standardenvs\.com\/auth\/sign-in"/);
  assert.match(html, /<meta property="og:image" content="https:\/\/standardenvs\.com\/assets\/og-image\.png"/);
});

test("the built page carries no count: the strip ships hidden with empty slots", () => {
  const html = readBuilt(site.out, "index.html");
  assert.doesNotMatch(html, /Counts from the deployment/);
  const strip = html.match(/<div[^>]*\bdata-counts\b[^>]*>[\s\S]*?(?=<section id="problem")/)?.[0] ?? "";
  assert.match(strip, /^<div[^>]*\shidden[\s>]/, "the strip is not hidden until the Worker fills it");
  assert.doesNotMatch(strip, /\d/, "the built strip holds a number");
  assert.equal(html.match(/data-count="(?:benchmarks|tasks|harnesses)"><\/(?:strong|span)>/g)?.length, 4, "a slot is missing or not empty");
});

test("the Worker fills every slot in the built page and shows the strip", () => {
  const filled = fillCounts(readBuilt(site.out, "index.html"), { benchmarks: 271, tasks: 140046, harnesses: 57 });
  assert.doesNotMatch(filled, /<div[^>]*\bdata-counts\b[^>]*\shidden[\s>]/, "the strip stays hidden");
  assert.equal(filled.match(/data-count="benchmarks">271</g)?.length, 2, "the strip and the Create step do not both show 271");
  assert.match(filled, /data-count="tasks">140,046</);
  assert.match(filled, /data-count="harnesses">57</);
  assert.match(filled, /fork tasks from <span data-count="benchmarks">271<\/span> open benchmarks/);
});

test("the early-access form stays folded behind its heading until asked for", () => {
  const html = readBuilt(site.out, "index.html");
  assert.match(html, /<details[^>]*data-access-fold[^>]*>\s*<summary[^>]*>\s*<h2 id="access-title">Get early access\.<\/h2>[\s\S]*?<\/summary>[\s\S]*?data-contact-form/, "the heading does not open the form");
  assert.doesNotMatch(html, /<details[^>]*data-access-fold[^>]*\bopen\b/, "the form starts open");
  assert.match(html, /a\[href\$=(\\?["'`])#access\1\]/, "the Get early access links do not open the form");
});

test("no text is set in the chart-mark grey, which is under 4.5:1 on the background", () => {
  assert.doesNotMatch(readAssets(site.out, ".css"), /(?<!-)color:\s*var\(--mark-muted\)/, "a text rule uses --mark-muted");
  assert.doesNotMatch(readBuilt(site.out, "index.html"), /<(?:g|text)\b[^>]*fill="var\(--mark-muted\)"/, "diagram text uses --mark-muted");
});

test("on a phone the Benchmarks leaderboard pins Model alone, on one line, so two data columns fit beside it", () => {
  const phone = [...readAssets(site.out, ".css").matchAll(/@media \(width<=600px\)\{((?:[^{}]*\{[^}]*\})*)\}/g)].map((m) => m[1]).join("");
  assert.match(phone, /\.pinRank\{[^}]*position:static/, "Rank stays pinned and takes half a phone's width");
  assert.match(phone, /\.pinModel\{[^}]*left:0/, "Model pins at the left edge once Rank scrolls away");
  assert.match(phone, /\.modelName\{[^}]*white-space:nowrap/, "a model name breaks mid-name, as gemini-4-/argon did");
  assert.match(phone, /th\.num\{[^}]*white-space:normal/, "a one-line Mean score heading leaves room for one data column at 390px");
  assert.doesNotMatch(phone, /\.modelCell\{[^}]*overflow-wrap:anywhere/);
});

test("on a phone the Rank heading stays stuck to the top while the leaderboard scrolls down", () => {
  const phone = [...readAssets(site.out, ".css").matchAll(/@media \(width<=600px\)\{((?:[^{}]*\{[^}]*\})*)\}/g)].map((m) => m[1]).join("");
  // Measured at 390px on 2026-11-14: after a 200px scroll the Rank heading sat at -199px, every other heading at 1px.
  assert.doesNotMatch(phone, /[ ,]\.pinRank\{[^}]*position:static/, "a static rule on every .pinRank unsticks the heading too");
  assert.match(phone, /th\.pinRank\{[^}]*left:auto/, "the heading drops only its sideways pin");
});

test("a sort heading has no border but tints on hover and keyboard focus, so it still reads as pressable", () => {
  const css = readAssets(site.out, ".css");
  const rule = css.match(/\.tableWrap \.sortButton\{[^}]*\}/)?.[0] ?? "";
  // These headings are a recorded exception to UI rule 1's visible button border (DESIGN.md).
  assert.doesNotMatch(rule, /[{;]border(-(top|right|bottom|left|width|style|color))?:/, "no border of any style on a sort heading");
  assert.doesNotMatch(rule, /[{;]background(-color)?:/, "the resting heading stays transparent, so the tint shows");
  assert.match(rule, /padding:/);
  assert.match(rule, /cursor:pointer/);
  // A selector list may share one rule, so each pseudo-class may be followed by more selectors.
  assert.match(css, /\.tableWrap \.sortButton:hover[^{}]*\{[^}]*background:var\(--rule\)/, "hover tints with the rule colour");
  assert.match(css, /\.tableWrap \.sortButton:focus-visible[^{}]*\{[^}]*background:var\(--rule\)/, "keyboard focus tints too");
  assert.match(css, /\.tableWrap \.sortButton:focus-visible\{[^}]*outline:2px solid/, "the focus ring stays");
});

test("a task's org, shown only on a shared name, never breaks inside itself, and a long name wraps inside the cell", /** Reads the built CSS, so it fails if the build drops either rule. */ () => {
  const css = readAssets(site.out, ".css");
  assert.match(css, /\.taskOrg\{[^}]*white-space:nowrap/);
  assert.match(css, /\.taskName\{[^}]*overflow-wrap:anywhere/, "an unbroken long name would widen the task table");
});

test("a table frame contains its absolutely placed text, so screen-reader counts never widen the page", () => {
  // Measured at 390px: each exact token count escaped to the unclipped fade host and made the page 526px wide.
  assert.match(readAssets(site.out, ".css"), /(^|\})\.tableWrap\{[^}]*position:relative/);
});

test("the diagrams' moving dots stop for readers who ask for reduced motion", () => {
  const html = readBuilt(site.out, "index.html");
  assert.match(readAssets(site.out, ".css"), /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[^{}]*?\.flow\s*\{\s*display:\s*none/, "no reduced-motion rule hides .flow");
  assert.doesNotMatch(html, /<style>\{`/, "a style block holds a JS expression, which Astro emits as literal text");
});

test("the about page marks composing from the library as next, not shipped", () => {
  const html = readBuilt(site.out, "about/index.html");
  assert.match(html, /Composing a benchmark straight from the library is next/, "composition reads as shipped");
});

test("the se.toml example is a manifest the platform accepts, read from the repository root", () => {
  const figure = readBuilt(site.out, "index.html").match(/<figure class="artifact">[\s\S]*?<\/figure>/)?.[0] ?? "";
  assert.match(figure, /^schema = 1$/m, "the example has no schema line, which RepoManifest requires");
  assert.match(figure, /at the repository root/, "the caption does not say where paths are read from");
});

test("the run step names local hardware beside subscriptions and keys", () => {
  assert.match(readBuilt(site.out, "index.html"), /Every run uses your own subscriptions, API keys or hardware\./);
});

test("the credential copy says where a saved key and sign-in go, and what a revoke clears", () => {
  const html = readBuilt(site.out, "index.html");
  assert.match(html, /Every key and sign-in you save is encrypted with AES-256-GCM under its own key, which Google Cloud KMS wraps, and we never show the full key again\./);
  assert.match(html, /Credential-shaped text is masked in logs and transcripts\./);
  assert.match(html, /A run on an API key usually goes through our gateway and gets a short-lived key for that job; a harness that can only use its provider's own key is given yours\./);
  assert.doesNotMatch(html, /and never yours/, "the copy says no run ever receives the saved key");
  assert.match(html, /A saved sign-in goes to the runs and plugin runners you start with it, and to its own provider when we refresh it, list its models or check its usage\./);
  assert.match(html, /Revoking a credential deletes our saved copy at once, and background sweeps then remove the gateway's copy and older copies kept to mask past run logs\./);
  assert.doesNotMatch(html, /once no run still uses it/, "revoke cleanup waits for no run; only a replaced key does");
  assert.doesNotMatch(html, /sign-in is sent only to/, "the copy says a sign-in reaches nothing beyond runs and refresh");
  assert.doesNotMatch(html, /only to a plugin runner/, "the copy says ordinary runs never receive a sign-in");
  assert.doesNotMatch(html, /within minutes/, "the copy promises a purge time the batched sweep cannot");
});

test("the opened access form stays closable and its first field comes into view", () => {
  const html = readBuilt(site.out, "index.html");
  assert.doesNotMatch(html, /preventScroll/, "focus can land on an off-screen field");
  assert.doesNotMatch(readAssets(site.out, ".css"), /\.accessFold\[open\]\s*>\s*summary\s*\{\s*display:\s*none/, "the open form hides its only close control");
});

test("section paragraph styles leave the eyebrow labels alone", () => {
  assert.match(readBuilt(site.out, "index.html"), /<section[^>]*class="block"[^>]*>\s*<p class="eyebrow">/);
  assert.match(readAssets(site.out, ".css"), /\.block\s*>\s*p:not\(\.eyebrow\)/, "the paragraph rule outranks .eyebrow and greys the labels");
});

test("no page of the site still says Coming soon", () => {
  for (const page of ["index.html", "about/index.html", "contact/index.html", "404.html"]) {
    const html = readBuilt(site.out, page);
    assert.ok(html, `${page} was not built`);
    assert.doesNotMatch(html, /Coming soon/, page);
  }
});

test("the about page is built and is about the company", () => {
  const html = readBuilt(site.out, "about/index.html");
  assert.ok(html, "about/index.html was not built");
  assert.match(html, /About Standard Environments/);
  assert.match(html, /href="\/contact\/"/);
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
