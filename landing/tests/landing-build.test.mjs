// The landing page, 404 page and shared assets survive the move into Astro.
// Test and hook callbacks (test, before) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { before, test } from "node:test";
import { parseHTML } from "linkedom";
import { mountFeatureFrames } from "../src/lib/feature-frames.ts";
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

test("the about page names Benchmark builder, Campaigns and 2x cloud compute as shipped", () => {
  const html = readBuilt(site.out, "about/index.html");
  assert.doesNotMatch(html, /Composing a benchmark straight from the library is next/, "shipped Benchmark builder still reads as next");
  assert.match(html, /Benchmark builder to assemble a custom benchmark from the library/);
  assert.match(html, /Campaigns let contributors split a run across their own credentials/);
  assert.match(html, /metered at 2× our cloud compute cost/);
});

test("the landing feature cards render 16:10 real-app slideshows, customer-only plugins, and the bespoke environments band", () => {
  const index = readBuilt(site.out, "index.html");
  assert.doesNotMatch(index, /every model and harness at once/i, "retired 'every model and harness at once' copy remains");
  assert.doesNotMatch(index, /every harness at once/i, "retired 'every harness at once' copy remains");
  assert.doesNotMatch(index, /write tasks in the browser/i, "retired browser task authoring copy remains");
  assert.doesNotMatch(index, /whether a lead is real/i, "retired ambiguous 'lead' copy remains");
  assert.doesNotMatch(index, /When public tasks aren't enough/i, "retired 'When public tasks aren't enough' hedge remains");
  assert.doesNotMatch(index, /Code review|Open Code Review|Alert triage/, "internal admin plugins leaked onto the public landing page");
  assert.doesNotMatch(index, /deckWide/, "a full-width card still spans the whole screen");
  assert.doesNotMatch(index, /<figure class="diagram heroDiagram">(?:(?!<\/figure>)[\s\S])*?<figcaption>/, "HeroDiagram renders a visitor-facing figcaption (UI rule 3)");
  assert.doesNotMatch(index, /0 reward hacking/, "diagram overclaims zero reward hacking instead of validity screening");
  assert.doesNotMatch(index, /<img[^>]*\bloading="eager"[^>]*\bslideImg\b|<img[^>]*\bslideImg\b[^>]*\bloading="eager"/, "below-the-fold slideshow images load eagerly");
  assert.doesNotMatch(index, /<button[^>]*\bdata-slide-btn=[^>]*\baria-pressed=/, "unpicked auto-advancing slide buttons announce a static aria-pressed state");
  assert.match(index, /<button[^>]*\bdata-video-toggle\b/, "the looping campaign video has no user pause control");
  assert.equal(index.match(/<source[^>]*\bmedia="\(prefers-reduced-motion:\s*no-preference\)"/g)?.length, 2, "video sources still download under prefers-reduced-motion");

  assert.match(index, /Build realistic business environments from your repo, or fork open benchmarks/);
  assert.match(index, /Harbor checks/);
  assert.match(index, /trace-to-skill/);
  assert.match(index, /skill-to-env/);
  assert.match(index, /Compare the model and harness configurations you actually deploy/);
  assert.match(index, /Separate real model gains from run-to-run noise, and see what each point costs/);
  assert.match(index, /Connect your full workflow, refine the skills with an agent, and ship a PR/);
  assert.match(index, /its own evaluation suite/);
  assert.match(index, /Benchmark builder/);
  assert.match(index, /Campaigns/);
  assert.match(index, /SE Analyze/);
  assert.match(index, /In-app plugins/);
  assert.match(index, /cloud compute metered at 2× cost/);
  assert.match(index, /Bespoke environments/);
  assert.match(index, /We build environments to address any business outcome or objective\./);
  assert.match(index, /href="\/contact\/\?type=workflow"/);

  assert.match(index, /data-slideshow="2"/, "Create is not a 2-slide real-screenshot slideshow");
  assert.equal(index.match(/data-slideshow="4"/g)?.length, 2, "Explore and Refine are not 4-slide real-screenshot slideshows");
  assert.equal(index.match(/<video\b/g)?.length, 1, "only Campaigns should render a Remotion <video> loop");

  for (const asset of [
    "assets/features/shots/create-1.webp",
    "assets/features/shots/create-2.webp",
    "assets/features/shots/run.webp",
    "assets/features/shots/explore-1.webp",
    "assets/features/shots/explore-2.webp",
    "assets/features/shots/explore-3.webp",
    "assets/features/shots/explore-4-v2.webp",
    "assets/features/shots/refine-1.webp",
    "assets/features/shots/refine-2.webp",
    "assets/features/shots/refine-3.webp",
    "assets/features/shots/refine-4.webp",
    "assets/features/shots/plugins.webp",
    "assets/features/campaigns-v3.mp4",
    "assets/features/campaigns-v3.webm",
    "assets/features/campaigns-v3-poster.webp",
  ]) {
    assert.ok(readBuilt(site.out, asset) !== null, `${asset} missing from built site`);
  }
  const css = readAssets(site.out, ".css");
  assert.doesNotMatch(css, /\.(?:howGrid|pillar)\b/, "orphaned .howGrid or .pillar rules remain in built CSS");
  assert.match(css, /\.deckCard\{[^}]*grid-template-rows:\s*subgrid/, "paired feature cards do not align their media frames across each row");
  assert.doesNotMatch(css, /slideBtn[^{]*\{[^}]*background(?:-color)?:\s*var\(--fg\)/, "slideshow buttons still fill with dark navy --fg");
  assert.match(css, /\.slideBtn\[aria-pressed=["']?true["']?\][^{]*\{[^}]*color-mix\(in srgb,\s*var\(--lime\)/, "picked slideshow button does not use the light lime tint");
  assert.match(css, /\.slideStage\s+\.slideImg\{[^}]*visibility:\s*hidden/, "inactive stacked slideshow images remain exposed to assistive technology");
  assert.match(css, /\.slideshow:hover\s+\.slideImg[^{]*\{[^}]*animation-play-state:\s*paused\s*!important/, "slideshow hover rule loses specificity against keyframe shorthand");
  assert.match(css, /\.slideBtn\[data-slide-btn=["']?0["']?\]:{1,2}before[^{]*\{[^}]*animation:\s*(?:11s\s+infinite\s+)?fade[24]Slide0/, "button highlight does not share the slide keyframe timeline");
  const reduced = [...css.matchAll(/@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{((?:[^{}]*\{[^}]*\})*)\}/g)].map((m) => m[1]).join("");
  assert.match(reduced, /\.flowVideo,\s*\.videoControls\s*\{\s*display:\s*none/, "reduced motion does not hide Remotion loops inside @media (prefers-reduced-motion: reduce)");
  assert.match(reduced, /\.slideshow\s+\.slideImg,\s*\.slideshow\s+\.slideBtn:{1,2}before\s*\{\s*animation:\s*none/, "reduced motion does not stop slideshow auto-advance inside @media (prefers-reduced-motion: reduce)");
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

/** Mount built index.html with controllable matchMedia and stubbed video load/play/pause calls. */
function mountIndexFrames(initialReduced = false) {
  const { document } = parseHTML(readBuilt(site.out, "index.html"));
  const listeners = [];
  const mediaList = {
    matches: initialReduced,
    /** Record reduced-motion change listeners. */
    addEventListener(_event, fn) {
      listeners.push(fn);
    },
  };
  const calls = [];
  const video = document.querySelector(".flowVideo");
  video.currentSrc = initialReduced ? "" : "/assets/features/campaigns-v3.mp4";
  /** Stub HTMLMediaElement.load() and mark currentSrc populated once motion is allowed. */
  video.load = () => {
    calls.push("load");
    if (!mediaList.matches) video.currentSrc = "/assets/features/campaigns-v3.mp4";
  };
  /** Stub HTMLMediaElement.play(). */
  video.play = () => {
    calls.push("play");
    return Promise.resolve();
  };
  /** Stub HTMLMediaElement.pause(). */
  video.pause = () => {
    calls.push("pause");
  };
  mountFeatureFrames(document, /** Return controllable MediaQueryList. */ () => mediaList);
  return {
    document,
    calls,
    /** Flip reduced-motion preference to *next* and notify listeners. */
    setReduced(next) {
      mediaList.matches = next;
      for (const fn of listeners) fn();
    },
  };
}

test("clicking a slide selector pins that slide, sets aria-pressed, and marks inactive slides aria-hidden", () => {
  const { document } = mountIndexFrames(false);
  const explore = document.querySelectorAll("[data-slideshow='4']")[0];
  const buttons = [...explore.querySelectorAll("[data-slide-btn]")];
  const slides = [...explore.querySelectorAll("[data-slide]")];

  assert.equal(explore.dataset.picked, undefined);
  buttons[2].click();

  assert.equal(explore.dataset.picked, "2");
  assert.deepEqual(
    buttons.map(/** Read aria-pressed from one button. */ (b) => b.getAttribute("aria-pressed")),
    ["false", "false", "true", "false"],
  );
  assert.deepEqual(
    slides.map(/** Read aria-hidden from one slide. */ (s) => s.getAttribute("aria-hidden")),
    ["true", "true", "false", "true"],
  );
});

test("video pause button stops and resumes playback, and turning off reduced motion reloads sources before play", () => {
  const { document, calls, setReduced } = mountIndexFrames(true);
  assert.deepEqual(calls, ["pause"], "initial reduced-motion mount should pause without loading video");

  calls.length = 0;
  setReduced(false);
  assert.deepEqual(calls, ["load", "play"], "disabling reduced motion after initial load must call load() before play()");

  calls.length = 0;
  const toggle = document.querySelector("[data-video-toggle]");
  toggle.click();
  assert.equal(toggle.getAttribute("aria-pressed"), "true");
  assert.equal(toggle.textContent, "Play");
  assert.deepEqual(calls, ["pause"]);

  calls.length = 0;
  setReduced(true);
  setReduced(false);
  assert.deepEqual(calls, ["pause", "pause"], "preference changes must not auto-resume a video the reader paused");

  calls.length = 0;
  toggle.click();
  assert.equal(toggle.getAttribute("aria-pressed"), "false");
  assert.equal(toggle.textContent, "Pause");
  assert.deepEqual(calls, ["play"]);
});
