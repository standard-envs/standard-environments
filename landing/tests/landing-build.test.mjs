// The landing page, 404 page and shared assets survive the move into Astro.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { before, test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { parseHTML } from "linkedom";
import { fillBenchmarks } from "../worker/benchmarks.ts";
import { fillCounts } from "../worker/counts.ts";
import { workerVars } from "../src/lib/site-config.ts";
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
  const filled = fillCounts(readBuilt(site.out, "index.html"), { benchmarks: 271, tasks: 140046, harnesses: 57, asOf: null });
  assert.doesNotMatch(filled, /<div[^>]*\bdata-counts\b[^>]*\shidden[\s>]/, "the strip stays hidden");
  assert.equal(filled.match(/data-count="benchmarks">271</g)?.length, 2, "the strip and the Create step do not both show 271");
  assert.match(filled, /data-count="tasks">140,046</);
  assert.match(filled, /data-count="harnesses">57</);
  assert.match(filled, /fork tasks from <span data-count="benchmarks">271<\/span> open benchmarks/);
});

/** Checks the built page ships an empty as-of line and the Worker's fill writes the stored date into it. */
test("the built page ships an empty as-of line, which the Worker fills with the stored date", () => {
  const html = readBuilt(site.out, "index.html");
  assert.match(html, /<p[^>]*\bdata-as-of\b[^>]*><\/p>/, "the as-of line is missing or not empty");
  const filled = fillCounts(html, { benchmarks: 271, tasks: 140046, harnesses: 57, asOf: "As of Nov 28, 2026" });
  assert.match(filled, /<p[^>]*\bdata-as-of\b[^>]*>As of Nov 28, 2026<\/p>/);
});

/** Checks the empty as-of line carries the class the built stylesheet hides while empty, so a missing date leaves no gap. */
test("the built stylesheet hides the as-of line while it is empty", () => {
  const html = readBuilt(site.out, "index.html");
  const slot = parseHTML(html).document.querySelector("[data-as-of]");
  assert.ok(slot.classList.contains("countsAsOf"), "the as-of line lost the class its hiding rule selects");
  assert.equal(slot.textContent, "", "the built as-of line is not empty");
  assert.match(readAssets(site.out, ".css") + html, /\.countsAsOf:empty\s*\{\s*display:\s*none/, "no built rule hides the empty as-of line");
});

/** Checks the built catalog page ships an empty `<main>` that the Worker fills with one link per card. */
test("the built benchmarks page ships an empty catalog the Worker fills with one link per card", () => {
  const built = readBuilt(site.out, "benchmarks/index.html");
  assert.match(built, /<main\b[^>]*\bdata-public-benchmark=[^>]*><\/main>/, "the built <main> is not empty");
  const cards = [{ listing_id: "8f0e2c1a-5b7d-4c3e-9a11-2d6f7e8a9b0c", name: "RandomBench", owner: null, task_count: 275 }];
  const filled = fillBenchmarks(built, cards);
  assert.match(filled, /<main\b[^>]*\bdata-public-benchmark=[^>]*><h1>Benchmarks<\/h1>[\s\S]*<a class="benchmarkCard" href="\/benchmarks\/\?listing=8f0e2c1a-/);
  assert.equal(filled.match(/<main\b/g)?.length, 1);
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

test(
  "the about page names Benchmark builder, Campaigns, configurable plugins, and post-early-access compute billing",
  /** Verify shipped capabilities, accurate plugin copy, and vision-plan billing timing on /about/. */
  () => {
    const html = readBuilt(site.out, "about/index.html");
    assert.doesNotMatch(html, /Composing a benchmark straight from the library is next/, "shipped Benchmark builder still reads as next");
    assert.doesNotMatch(html, /evaluation suites?/i, "private repo plugin evals should not be promised as visitor-runnable suites on /about/");
    assert.doesNotMatch(
      html,
      /no network|network-isolated|separate (?:isolated )?grader\b/i,
      "unqualified separate/no-network grader claims misstate in-place multi-step and shared-verifier grading on /about/",
    );
    assert.doesNotMatch(html, /billing off during early access/, "untraced early-access billing switch claim remains on /about/");
    assert.doesNotMatch(html, /metered at 2×/, "unannounced internal markup rate should not appear as current pricing on /about/");
    assert.match(html, /Benchmark builder to assemble a custom benchmark from the library/);
    assert.match(html, /Built-in agent plugins run on the model, harness and credential you choose/);
    assert.match(
      html,
      /single-step tasks with a separate verifier grade on a second machine from the declared artifacts, while multi-step and shared-verifier tasks grade in place/,
    );
    assert.match(html, /Campaigns let contributors split a run across their own credentials/);
    assert.match(html, /hosted runs are billed at cost plus a margin once early access ends\./);
  },
);

test(
  "the landing page drops retired copy, diagram captions, eager slide loads, and static slide aria-pressed attributes",
  /** Guard against retired landing claims, UI rule 3 diagram captions, and invalid slide/video markup. */
  () => {
    const index = readBuilt(site.out, "index.html");
    assert.doesNotMatch(index, /every model and harness at once/i, "retired 'every model and harness at once' copy remains");
    assert.doesNotMatch(index, /every harness at once/i, "retired 'every harness at once' copy remains");
    assert.doesNotMatch(index, /write tasks in the browser/i, "retired browser task authoring copy remains");
    assert.doesNotMatch(index, /whether a lead is real/i, "retired ambiguous 'lead' copy remains");
    assert.doesNotMatch(index, /When public tasks aren't enough/i, "retired 'When public tasks aren't enough' hedge remains");
    assert.doesNotMatch(index, /Reruns that start automatically/i, "retired 'Next: Reruns that start automatically...' copy remains");
    assert.doesNotMatch(index, /up to 20 model and harness configurations/i, "lineup selector cap misread as a product configuration cap");
    assert.doesNotMatch(index, /evaluation suites?/i, "private repo plugin evals should not be promised as visitor-runnable suites");
    assert.doesNotMatch(index, /per-role/i, "conversational plugins have a single pick rather than per-role routing");
    assert.doesNotMatch(index, /no network/i, "rubric-judge graders use host allowlists rather than running with no network");
    assert.doesNotMatch(index, /metered at 2×/i, "unannounced internal markup rate should not appear as current pricing");
    assert.doesNotMatch(index, /2 · Cost frontier/, "explore-2.webp shows Outcome and quality, not Cost frontier");
    assert.doesNotMatch(
      index,
      /Offline verifier VM|Isolated verifier VM|ISOLATED SANDBOX PAIR|separate grader VM|The grader runs in a separate|network-isolated (?:verifier|grader)/i,
      "unqualified separate-VM or network-isolated grader claims misstate in-place multi-step/shared-verifier grading and host allowlists",
    );
    assert.doesNotMatch(index, /Code review|Open Code Review|Alert triage/, "internal admin plugins leaked onto the public landing page");
    assert.doesNotMatch(index, /deckWide/, "a full-width card still spans the whole screen");
    assert.doesNotMatch(index, /0 reward hacking/, "diagram overclaims zero reward hacking instead of validity screening");
    assert.doesNotMatch(index, /Re-test on every model release, harness bump, or prompt PR/, "BespokeDiagram renders a bottom caption line (UI rule 3)");
    assert.doesNotMatch(
      readFileSync(new URL("../src/components/FeatureFrames.astro", import.meta.url), "utf8"),
      /type\s+SlideDeck\b/,
      "FeatureFrames.astro must not cap SLIDESHOWS to fixed tuple lengths",
    );

    const { document } = parseHTML(index);
    const bespokeOuter = document.querySelector('.bespokeDiagram rect[x="232"][y="48"]');
    assert.equal(bespokeOuter?.getAttribute("fill"), "var(--bg)", "outer sandbox pane must contrast with inner --raised cards in dark mode");
    const stackLabel = [...document.querySelectorAll(".bespokeDiagram text")].find(
      /** Match the Model x Harness x Skills badge text element. */ (el) => (el.textContent ?? "").includes("Model × Harness × Skills"),
    );
    assert.equal(stackLabel?.getAttribute("font-weight"), "600");
    for (const diagram of document.querySelectorAll("figure.diagram")) {
      assert.equal(diagram.querySelector("figcaption"), null, "a landing diagram renders a visitor-facing figcaption (UI rule 3)");
    }
    for (const slide of document.querySelectorAll("img.slideImg")) {
      assert.equal(slide.getAttribute("loading"), "lazy", "below-the-fold slideshow images must load lazily");
    }
    for (const btn of document.querySelectorAll("[data-slide-btn]")) {
      assert.equal(btn.hasAttribute("aria-pressed"), false, "unpicked auto-advancing slide buttons must not announce aria-pressed");
    }
    const video = document.querySelector("video.flowVideo");
    assert.ok(video, "Campaigns video missing");
    assert.equal(video.hasAttribute("autoplay"), false, "offscreen campaign video should wait for IntersectionObserver rather than autoplay");
    const toggle = document.querySelector("[data-video-toggle]");
    assert.ok(toggle, "the looping campaign video has no user pause control");
    assert.equal(toggle.hasAttribute("aria-pressed"), false, "action button flipping Pause/Play must not also set aria-pressed");
    assert.equal(toggle.getAttribute("aria-label"), "Pause campaign animation");
    assert.equal(document.querySelectorAll('source[media="(prefers-reduced-motion: no-preference)"]').length, 2);
  },
);

test(
  "the landing feature cards render shipped copy, 2-, 3-, and 4-slide decks, and the bespoke environments band",
  /** Check present headlines, plugin eval copy, bespoke workflow link, enlarged loop diagram, and slideshow counts. */
  () => {
    const index = readBuilt(site.out, "index.html");
    assert.match(index, /Build realistic business environments from your repo, or fork open benchmarks/);
    assert.match(index, /Harbor checks/);
    assert.match(index, /trace-to-skill/);
    assert.match(index, /skill-to-env/);
    assert.match(index, /Compare the models and harnesses you actually use/);
    assert.match(index, /Separate real model gains from run-to-run noise, and see what each point costs/);
    assert.match(index, /Compare your model and harness configurations on shared tasks/);
    assert.match(index, /Connect your full workflow, refine the skills with an agent, and ship a PR/);
    assert.match(
      index,
      /Run <b>Benchmark builder<\/b>, <b>SE Analyze<\/b>, <b>Task QA<\/b>, and <b>Skill refinement<\/b> on the CLI, model, and saved subscription or API key you pick in <b>Settings → Plugins<\/b>\./,
    );
    assert.match(
      index,
      /Single-step tasks with a separate verifier grade on a second machine from the recorded output, while multi-step and shared-verifier tasks grade in place\./,
    );
    assert.match(index, /Harbor verifier/);
    assert.match(index, /2 · Outcome &amp; intervals|2 · Outcome & intervals/);
    assert.match(index, /Outcome and quality section ranking nine model groups/);
    assert.match(index, /reasoning effort, judge, rounds, concurrency, and retries\./);
    assert.doesNotMatch(index, /4 · Edited vs Committed/, "redundant Edited vs Committed launch-form slide remains in Refine");
    assert.match(index, /viewBox="32 34 356 292"/, "LoopDiagram viewBox was not tightened to enlarge the loop illustration");
    assert.match(index, /Campaigns/);
    assert.match(index, /In-app plugins/);
    assert.match(index, /Bespoke environments/);
    assert.match(index, /We build environments to address any business outcome or objective\./);
    assert.match(index, /href="\/contact\/\?type=workflow"/);

    assert.equal(index.match(/data-slideshow="2"/g)?.length, 1, "Create must be a 2-slide real-screenshot slideshow");
    assert.equal(index.match(/data-slideshow="3"/g)?.length, 1, "Refine must be a 3-slide real-screenshot slideshow");
    assert.equal(index.match(/data-slideshow="4"/g)?.length, 1, "Explore must be a 4-slide real-screenshot slideshow");
    assert.equal(index.match(/<video\b/g)?.length, 1, "only Campaigns should render a Remotion <video> loop");
  },
);

/** Parse an HTML srcset attribute into [{ path, width }] entries, rejecting missing or malformed width descriptors. */
function parseSrcsetCandidates(srcset) {
  return srcset.split(",").map(/** Parse one "<url> <N>w" candidate entry. */ (raw) => {
    const match = raw.trim().match(/^\/(assets\/features\/[^\s]+\.webp)\s+(\d+)w$/);
    assert.ok(match, `malformed srcset candidate: ${JSON.stringify(raw)}`);
    return { path: match[1], width: Number(match[2]) };
  });
}

/** Read VP8L chunk tag and encoded { width, height } from a shipped WebP file buffer. */
function readVp8lSize(buf, label) {
  const chunk = buf.subarray(12, 16).toString("ascii");
  assert.equal(chunk, "VP8L", `${label} must use lossless/near-lossless VP8L ARGB (found ${JSON.stringify(chunk)})`);
  assert.equal(buf[20], 0x2f, `${label} missing VP8L 0x2f signature byte`);
  const bits = buf.readUInt32LE(21);
  return { width: (bits & 0x3fff) + 1, height: ((bits >> 14) & 0x3fff) + 1 };
}

const EXPECTED_SHOT_SLUGS = [
  "create-1-v3",
  "create-2-v3",
  "run-v3",
  "explore-1-v3",
  "explore-2-v4",
  "explore-3-v3",
  "explore-4-v3",
  "refine-1-v3",
  "refine-2-v3",
  "refine-3-v3",
  "plugins-v3",
];

/** Read each feature card's ordered { kicker, labels, srcs, altPrefixes } from built index.html. */
function readCardMediaMap(document) {
  return [...document.querySelectorAll(".deckCard")].map(/** Extract one card's media bindings. */ (card) => ({
    kicker: card.querySelector(".deckK")?.textContent?.trim() ?? "",
    labels: [...card.querySelectorAll("[data-slide-btn]")].map(/** Read slide button label. */ (b) => b.textContent?.trim() ?? ""),
    srcs: [...card.querySelectorAll("img.mediaShot")].map(/** Read screenshot src. */ (img) => img.getAttribute("src") ?? ""),
    altPrefixes: [...card.querySelectorAll("img.mediaShot")].map(/** Read leading words of alt text. */ (img) => (img.getAttribute("alt") ?? "").slice(0, 28)),
  }));
}

test(
  "each feature card binds its ordered slides and pairs every srcset descriptor with VP8L dimensions",
  /** Verify ordered per-card slide bindings and check srcset width descriptors against VP8L binary dimensions. */
  () => {
    assert.throws(
      /** Reject a candidate whose 640w substring lives only in the filename with no width descriptor. */ () =>
        parseSrcsetCandidates("/assets/features/shots/run-v3-640w.webp"),
      /malformed srcset candidate/,
    );
    const { document } = parseHTML(readBuilt(site.out, "index.html"));
    assert.deepEqual(readCardMediaMap(document), [
      {
        kicker: "1 · Create",
        labels: ["1 · Workbench & checks", "2 · Benchmark builder"],
        srcs: ["/assets/features/shots/create-1-v3.webp", "/assets/features/shots/create-2-v3.webp"],
        altPrefixes: ["Task Workbench showing an is", "Build with agent workspace w"],
      },
      {
        kicker: "2 · Run",
        labels: [],
        srcs: ["/assets/features/shots/run-v3.webp"],
        altPrefixes: ["Launch benchmark screen conf"],
      },
      {
        kicker: "3 · Explore",
        labels: ["1 · Cost & tokens", "2 · Outcome & intervals", "3 · Significance", "4 · SE Analyze"],
        srcs: [
          "/assets/features/shots/explore-1-v3.webp",
          "/assets/features/shots/explore-2-v4.webp",
          "/assets/features/shots/explore-3-v3.webp",
          "/assets/features/shots/explore-4-v3.webp",
        ],
        altPrefixes: [
          "RandomBench Analyze board co",
          "RandomBench Outcome and qual",
          "RandomBench Head to head and",
          "SE Analyze master summary ar",
        ],
      },
      {
        kicker: "4 · Refine",
        labels: ["1 · Repo sync", "2 · Task QA & diff", "3 · Prompts editor"],
        srcs: [
          "/assets/features/shots/refine-1-v3.webp",
          "/assets/features/shots/refine-2-v3.webp",
          "/assets/features/shots/refine-3-v3.webp",
        ],
        altPrefixes: [
          "Support Escalation & Refund ",
          "Task QA conversation explain",
          "Prompts workspace editing re",
        ],
      },
      {
        kicker: "Campaigns",
        labels: [],
        srcs: ["/assets/features/campaigns-v3-poster-v2.webp"],
        altPrefixes: ["RandomBench campaign board s"],
      },
      {
        kicker: "In-app plugins",
        labels: [],
        srcs: ["/assets/features/shots/plugins-v3.webp"],
        altPrefixes: ["Settings Plugins screen show"],
      },
    ]);

    for (const img of document.querySelectorAll("img.mediaShot")) {
      const src = img.getAttribute("src") ?? "";
      const entries = parseSrcsetCandidates(img.getAttribute("srcset") ?? "");
      const expectedWidths = img.classList.contains("reducedOnly") ? [640, 1280] : [640, 1280, 1920];
      assert.deepEqual(entries.map(/** Extract parsed width descriptor. */ (e) => e.width), expectedWidths, `unexpected widths on ${src}`);
      for (const { path: candidatePath, width: descriptorWidth } of entries) {
        assert.ok(readBuilt(site.out, candidatePath) !== null, `${candidatePath} missing from built site`);
        const actual = readVp8lSize(readFileSync(join(site.out, candidatePath)), candidatePath);
        assert.equal(actual.width, descriptorWidth, `${candidatePath} VP8L width ${actual.width} != ${descriptorWidth}w`);
        assert.equal(actual.width * 10, actual.height * 16, `${candidatePath} (${actual.width}x${actual.height}) is not 16:10`);
      }
      assert.ok(img.getAttribute("sizes"), `missing sizes attribute on ${src}`);
    }
  },
);

test(
  "the built site ships the exact feature media inventory and omits retired assets",
  /** Verify rendered media paths match the expected VP8L/video inventory in dist/ and retired files stay absent. */
  () => {
    const { document } = parseHTML(readBuilt(site.out, "index.html"));
    const renderedPaths = new Set([
      ...[...document.querySelectorAll("img.mediaShot")].map(
        /** Extract rendered feature screenshot src path without leading slash. */ (el) => (el.getAttribute("src") ?? "").replace(/^\//, ""),
      ),
      ...[...document.querySelectorAll("img.mediaShot")].flatMap(
        /** Extract every parsed srcset candidate path. */ (el) => parseSrcsetCandidates(el.getAttribute("srcset") ?? "").map(/** Return path. */ (e) => e.path),
      ),
      ...[...document.querySelectorAll("video.flowVideo")].map(
        /** Extract rendered campaign video poster path without leading slash. */ (el) => (el.getAttribute("poster") ?? "").replace(/^\//, ""),
      ),
      ...[...document.querySelectorAll("video.flowVideo source")].map(
        /** Extract rendered campaign video source path without leading slash. */ (el) => (el.getAttribute("src") ?? "").replace(/^\//, ""),
      ),
    ]);
    const expectedAssets = [
      ...EXPECTED_SHOT_SLUGS.flatMap(/** Expand each shot slug into its 640w, 1280w, and 1920w WebP paths. */ (slug) => [
        `assets/features/shots/${slug}-640w.webp`,
        `assets/features/shots/${slug}-1280w.webp`,
        `assets/features/shots/${slug}.webp`,
      ]),
      "assets/features/campaigns-v3.mp4",
      "assets/features/campaigns-v3.webm",
      "assets/features/campaigns-v3-poster-640w.webp",
      "assets/features/campaigns-v3-poster-v2.webp",
    ];
    assert.deepEqual([...renderedPaths].sort(), [...expectedAssets].sort(), "rendered media paths in index.html drifted from expected assets");
    for (const asset of expectedAssets) {
      assert.ok(readBuilt(site.out, asset) !== null, `${asset} missing from built site`);
      if (asset.endsWith(".webp")) readVp8lSize(readFileSync(join(site.out, asset)), asset);
    }
    for (const retired of [
      "assets/features/shots/create-1.webp",
      "assets/features/shots/create-2.webp",
      "assets/features/shots/run.webp",
      "assets/features/shots/run-v2.webp",
      "assets/features/shots/explore-1.webp",
      "assets/features/shots/explore-2.webp",
      "assets/features/shots/explore-2-v3-640w.webp",
      "assets/features/shots/explore-2-v3-1280w.webp",
      "assets/features/shots/explore-2-v3.webp",
      "assets/features/shots/explore-3.webp",
      "assets/features/shots/explore-4.webp",
      "assets/features/shots/explore-4-v2.webp",
      "assets/features/shots/refine-1.webp",
      "assets/features/shots/refine-2.webp",
      "assets/features/shots/refine-3.webp",
      "assets/features/shots/refine-4.webp",
      "assets/features/shots/refine-4-v2.webp",
      "assets/features/shots/plugins.webp",
      "assets/features/campaigns-v3-poster.webp",
    ]) {
      assert.equal(readBuilt(site.out, retired), null, `retired ${retired} still ships in dist/`);
    }
  },
);

test(
  "the built CSS emits discrete step-end slideshow keyframes, subgrid alignment, and cascade-ordered overrides",
  /** Check emitted CSS rules and source order; live computed styles are verified in Chrome, not linkedom. */
  () => {
    const { document } = parseHTML(readBuilt(site.out, "index.html"));
    const css = readAssets(site.out, ".css");
    assert.doesNotMatch(css, /\.(?:howGrid|pillars?)\b/, "orphaned .howGrid, .pillar, or .pillars rules remain in built CSS");
    assert.doesNotMatch(css, /\.diagram\s+figcaption\b/, "orphaned .diagram figcaption rule remains in built CSS");
    assert.match(css, /\.problemGrid\s+\.loopDiagram\{[^}]*max-width:\s*440px/, "Problem LoopDiagram max-width was not enlarged");
    assert.match(css, /\.deckCard\{[^}]*grid-template-rows:\s*subgrid/, "paired feature cards do not align their media frames across each row");
    assert.doesNotMatch(css, /slideBtn[^{]*\{[^}]*background(?:-color)?:\s*var\(--fg\)/, "slideshow buttons still fill with dark navy --fg");
    assert.match(css, /\.slideBtn\[aria-pressed=["']?true["']?\][^{]*\{[^}]*color-mix\(in srgb,\s*var\(--lime\)/, "picked slideshow button does not use the light lime tint");
    assert.match(css, /\.slideStage\s+\.slideImg\{[^}]*visibility:\s*hidden/, "inactive stacked slideshow images remain exposed to assistive technology");

    for (const el of document.querySelectorAll("[data-slideshow]")) {
      const count = el.getAttribute("data-slideshow");
      assert.match(
        css,
        new RegExp(`\\.slideshow\\[data-slideshow=["']?${count}["']?\\]:not\\(\\[data-picked\\]\\)`),
        `missing CSS keyframe selector for data-slideshow="${count}"`,
      );
    }
    assert.match(
      css,
      /\.slideBtn\[data-slide-btn=["']?0["']?\]:{1,2}before[^{]*\{[^}]*animation:[^;}]*(?:step-end|steps\(1)/,
      "slideshows must step discretely so hover pause never freezes two blended partial-opacity slides",
    );

    const anim3At = css.search(/\.slideshow\[data-slideshow=["']?3["']?\]:not\(\[data-picked\]\)/);
    const anim4At = css.search(/\.slideshow\[data-slideshow=["']?4["']?\]:not\(\[data-picked\]\)/);
    const hoverPauseAt = css.search(/\.slideshow:hover\s+\.slideImg[^{]*\{[^}]*animation-play-state:\s*paused\s*!important/);
    const pickedStopAt = css.search(/\.slideshow\[data-picked\]\s+\.slideImg[^{]*\{[^}]*animation:\s*none\s*!important/);
    assert.ok(anim3At >= 0 && hoverPauseAt > anim3At, "hover pause !important rule must follow the 3-slide animation rule");
    assert.ok(anim4At >= 0 && hoverPauseAt > anim4At, "hover pause !important rule must follow the 4-slide animation rule");
    assert.ok(pickedStopAt > hoverPauseAt, "[data-picked] animation:none !important rule must follow the hover pause rule");

    const reduced = [...css.matchAll(/@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{((?:[^{}]*\{[^}]*\})*)\}/g)].map(/** Extract media body. */ (m) => m[1]).join("");
    assert.match(reduced, /\.flowVideo,\s*\.videoControls\s*\{\s*display:\s*none/, "reduced motion does not hide Remotion loops");
    assert.match(reduced, /\.slideshow\s+\.slideImg,\s*\.slideshow\s+\.slideBtn:{1,2}before\s*\{\s*animation:\s*none\s*!important/, "reduced motion does not stop slideshow auto-advance");
  },
);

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

/** Checks the built robots.txt allows every crawler to read every page and names the sitemap at the site's own origin. */
test("robots.txt allows every crawler and names the sitemap at the site origin", () => {
  const lines = (readBuilt(site.out, "robots.txt") ?? "").split("\n");
  assert.ok(lines.includes("User-agent: *"), "robots.txt does not address every crawler");
  assert.ok(lines.includes("Allow: /"), "robots.txt does not allow the whole site");
  assert.ok(!lines.some((line) => line.startsWith("Disallow:")), "robots.txt blocks a path");
  assert.ok(lines.includes(`Sitemap: ${workerVars().SITE_ORIGIN}/sitemap.xml`), "robots.txt names no sitemap at the site origin");
});

/** Checks every `Sitemap:` line in robots.txt names this site's origin and a built file, and `/sitemap.xml` is the index that lists `sitemap-0.xml`. */
test("the sitemap robots.txt names is built, and is the index of the page sitemap", () => {
  const named = (readBuilt(site.out, "robots.txt") ?? "").split("\n").filter((line) => line.startsWith("Sitemap: "));
  assert.ok(named.length > 0, "robots.txt names no sitemap");
  for (const line of named) {
    const url = new URL(line.slice(9));
    assert.equal(url.origin, workerVars().SITE_ORIGIN, `${line} names another site`);
    assert.ok(readBuilt(site.out, url.pathname.slice(1)), `${line} points at nothing that was built`);
  }
  assert.equal(readBuilt(site.out, "sitemap.xml"), readBuilt(site.out, "sitemap-index.xml"), "sitemap.xml is not the built sitemap index");
  assert.match(readBuilt(site.out, "sitemap.xml"), /<loc>[^<]*\/sitemap-0\.xml<\/loc>/, "the index lists no page sitemap");
  assert.match(readBuilt(site.out, "sitemap-0.xml"), /<loc>[^<]*\/terms\/<\/loc>/, "the page sitemap omits a public page");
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

const CAMPAIGNS_VIDEO_SRC = "/assets/features/campaigns-v3.mp4";

/** Mount built index.html by running Astro's emitted feature-frames client script in a VM context. */
function mountIndexFrames({ initialReduced = false, rejectPlay = false, withObserver = false, stripScript = false } = {}) {
  const { document } = parseHTML(readBuilt(site.out, "index.html"));
  const listeners = [];
  const mediaList = {
    matches: initialReduced,
    /** Record reduced-motion change listeners. */
    addEventListener(_event, fn) {
      listeners.push(fn);
    },
  };
  const observerEntries = [];
  if (withObserver) {
    /** Controllable IntersectionObserver stub attached to document.defaultView. */
    class StubIntersectionObserver {
      /** Store intersection callback *cb*. */
      constructor(cb) {
        this.cb = cb;
      }
      /** Record observed *target* element. */
      observe(target) {
        observerEntries.push({ cb: this.cb, target });
      }
    }
    document.defaultView.IntersectionObserver = StubIntersectionObserver;
  } else {
    document.defaultView.IntersectionObserver = undefined;
  }

  let shouldReject = rejectPlay;
  const calls = [];
  const video = document.querySelector(".flowVideo");
  video.currentSrc = initialReduced ? "" : CAMPAIGNS_VIDEO_SRC;
  /** Stub HTMLMediaElement.load() and mark currentSrc populated once motion is allowed. */
  video.load = () => {
    calls.push("load");
    if (!mediaList.matches) video.currentSrc = CAMPAIGNS_VIDEO_SRC;
  };
  /** Stub HTMLMediaElement.play() with controllable rejection. */
  video.play = () => {
    calls.push("play");
    return shouldReject ? Promise.reject(new Error("NotAllowedError")) : Promise.resolve();
  };
  /** Stub HTMLMediaElement.pause(). */
  video.pause = () => {
    calls.push("pause");
  };

  const featureScript = [...document.querySelectorAll('script[type="module"]')].find(
    /** Match the emitted inline bundle that wires feature slideshows and video players. */
    (el) => (el.textContent ?? "").includes("[data-slideshow]"),
  );
  if (!stripScript) {
    assert.ok(featureScript?.textContent, "built index.html did not emit the feature-frames module script");
    vm.runInNewContext(featureScript.textContent, {
      document,
      /** Return controllable MediaQueryList to the shipped script. */
      matchMedia: () => mediaList,
      IntersectionObserver: document.defaultView.IntersectionObserver,
    });
  }
  return {
    document,
    calls,
    /** Flip whether play() rejects on subsequent calls. */
    setRejectPlay(next) {
      shouldReject = next;
    },
    /** Flip reduced-motion preference to *next* and notify listeners. */
    setReduced(next) {
      mediaList.matches = next;
      for (const fn of listeners) fn();
    },
    /** Notify IntersectionObserver callbacks with *isIntersecting*. */
    setIntersecting(isIntersecting) {
      for (const { cb, target } of observerEntries) cb([{ target, isIntersecting }]);
    },
  };
}

test(
  "clicking a slide selector pins that slide, sets aria-pressed, and marks inactive slides aria-hidden",
  /** Verify shipped client script wires slide clicks and controls stay inert if that script is omitted. */
  () => {
    const unmounted = mountIndexFrames({ initialReduced: false, stripScript: true });
    unmounted.document.querySelectorAll("[data-slideshow='4']")[0].querySelectorAll("[data-slide-btn]")[2].click();
    assert.equal(
      unmounted.document.querySelectorAll("[data-slideshow='4']")[0].dataset.picked,
      undefined,
      "slide buttons should stay unwired when the emitted feature script does not run",
    );

    const { document } = mountIndexFrames({ initialReduced: false });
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
  },
);

test(
  "video pause button updates textContent and aria-label together and reloads sources after reduced motion",
  /** Verify live reduced-motion pause during active playback, label parity, and manual pause persistence. */
  () => {
    const { document, calls, setReduced } = mountIndexFrames({ initialReduced: true });
    assert.deepEqual(calls, ["pause"], "initial reduced-motion mount should pause without loading video");

    calls.length = 0;
    setReduced(false);
    assert.deepEqual(calls, ["load", "play"], "disabling reduced motion after initial load must call load() before play()");

    calls.length = 0;
    setReduced(true);
    assert.deepEqual(calls, ["pause"], "enabling reduced motion during active playback must pause the playing video");
    calls.length = 0;
    setReduced(false);
    assert.deepEqual(calls, ["play"], "clearing reduced motion when not manually paused must resume playback");

    calls.length = 0;
    const toggle = document.querySelector("[data-video-toggle]");
    toggle.click();
    assert.equal(toggle.hasAttribute("aria-pressed"), false);
    assert.equal(toggle.textContent.trim(), "Play");
    assert.equal(toggle.getAttribute("aria-label"), "Play campaign animation");
    assert.deepEqual(calls, ["pause"]);

    calls.length = 0;
    setReduced(true);
    setReduced(false);
    assert.deepEqual(calls, ["pause", "pause"], "preference changes must not auto-resume a video the reader paused");

    calls.length = 0;
    toggle.click();
    assert.equal(toggle.hasAttribute("aria-pressed"), false);
    assert.equal(toggle.textContent.trim(), "Pause");
    assert.equal(toggle.getAttribute("aria-label"), "Pause campaign animation");
    assert.deepEqual(calls, ["play"]);
  },
);

test(
  "autoplay rejection flips the campaign toggle to Play so a single click retries playback",
  /** Verify rejected play() promises restore the Play state and accessible name. */
  async () => {
    const { document, calls, setRejectPlay } = mountIndexFrames({ rejectPlay: true });
    await Promise.resolve();
    const toggle = document.querySelector("[data-video-toggle]");
    assert.equal(toggle.textContent.trim(), "Play", "rejected autoplay must not leave the button saying Pause");
    assert.equal(toggle.getAttribute("aria-label"), "Play campaign animation");

    calls.length = 0;
    setRejectPlay(false);
    toggle.click();
    await Promise.resolve();
    assert.deepEqual(calls, ["play"], "first click after rejected autoplay must retry play()");
    assert.equal(toggle.textContent.trim(), "Pause");
    assert.equal(toggle.getAttribute("aria-label"), "Pause campaign animation");
  },
);

test(
  "campaign video waits for IntersectionObserver visibility and pauses offscreen without losing user state",
  /** Verify offscreen video stays paused until intersecting and respects manual pause across scroll. */
  () => {
    const { document, calls, setIntersecting } = mountIndexFrames({ withObserver: true });
    assert.deepEqual(calls, ["pause"], "offscreen video should stay paused before entering the viewport");

    calls.length = 0;
    setIntersecting(true);
    assert.deepEqual(calls, ["play"], "entering the viewport starts playback");

    calls.length = 0;
    setIntersecting(false);
    assert.deepEqual(calls, ["pause"], "leaving the viewport pauses decoding");

    calls.length = 0;
    setIntersecting(true);
    assert.deepEqual(calls, ["play"], "re-entering the viewport resumes when not user-paused");

    const toggle = document.querySelector("[data-video-toggle]");
    toggle.click();
    calls.length = 0;
    setIntersecting(false);
    setIntersecting(true);
    assert.deepEqual(calls, ["pause", "pause"], "re-entering the viewport must not override manual Pause");
  },
);

test(
  "scrolling offscreen during a pending play() ignores AbortError and resumes when scrolling back",
  /** Verify pause-induced AbortError rejections do not flip data-paused to manual pause. */
  async () => {
    const { document, calls, setIntersecting } = mountIndexFrames({ withObserver: true });
    const video = document.querySelector(".flowVideo");
    let rejectPending = null;
    /** Return a pending promise on first play() and resolve subsequent plays. */
    video.play = () => {
      calls.push("play");
      if (!rejectPending) {
        return new Promise(/** Hold pending play rejection handle. */ (_resolve, reject) => {
          rejectPending = reject;
        });
      }
      return Promise.resolve();
    };
    /** Reject any in-flight play() with AbortError when pause() interrupts it. */
    video.pause = () => {
      calls.push("pause");
      if (rejectPending) {
        const abort = Object.assign(new Error("The play() request was interrupted by a call to pause()."), {
          name: "AbortError",
        });
        const fn = rejectPending;
        rejectPending = null;
        fn(abort);
      }
    };

    calls.length = 0;
    setIntersecting(true);
    setIntersecting(false);
    await Promise.resolve();

    const toggle = document.querySelector("[data-video-toggle]");
    assert.equal(toggle.textContent.trim(), "Pause", "offscreen AbortError must not mark the toggle as Play");
    assert.equal(toggle.getAttribute("aria-label"), "Pause campaign animation");

    calls.length = 0;
    setIntersecting(true);
    await Promise.resolve();
    assert.deepEqual(calls, ["play"], "re-entering the viewport after an interrupted play() must resume playback");
  },
);

/** Checks the built terms page has its title and all sixteen sections. */
test("the terms page is built at /terms/ with its title and the sections it covers", () => {
  const html = readBuilt(site.out, "terms/index.html");
  assert.ok(html, "terms/index.html was not built");
  assert.match(html, /<h1>Terms of service<\/h1>/);
  for (const heading of ["Accounts and access", "Your content and model providers", "The platform and its library", "Acceptable use", "Fees", "Privacy", "Beta and early access", "Availability and changes", "Disclaimers and liability", "Indemnification", "Third-party services", "Feedback", "Copyright complaints", "Suspension and termination", "Dispute resolution", "Contact us"]) {
    assert.match(html, new RegExp(`<h2[^>]*>${heading}</h2>`), `no "${heading}" section`);
  }
});

/** Checks the built terms page has no placeholder and names the Worker's contact address. */
test("the terms page has no placeholder left, and names the Worker's contact address", () => {
  const html = readBuilt(site.out, "terms/index.html");
  assert.doesNotMatch(html, /\[pending/, "a placeholder is still in the page");
  assert.doesNotMatch(html, /data-placeholder/, "a placeholder mark is still in the page");
  const contact = workerVars().CONTACT_TO;
  assert.ok(html.includes(`href="mailto:${contact}"`), "the contact link does not name the Worker's CONTACT_TO");
});

/** Checks no page, layout or component but SiteFooter renders a footer element, so a new page cannot ship its own. */
test("SiteFooter is the only source that renders a footer element", () => {
  const src = fileURLToPath(new URL("../src/", import.meta.url));
  const own = readdirSync(src, { recursive: true }).filter(/** Keeps each source file whose text contains a footer element. */ (file) => /\.(astro|[cm]?[jt]sx?|mdx?|html)$/.test(file) && /<footer\b/i.test(readFileSync(join(src, file), "utf8")));
  assert.deepEqual(own, ["components/SiteFooter.astro"], "a source other than SiteFooter renders its own footer");
});

/** Checks every built page renders the same single footer of plain links, which never names Harbor and shows Blog only when the blog was built. */
test("every built page renders one identical footer of plain links", () => {
  const pages = readdirSync(site.out, { recursive: true }).filter(/** Keeps the built HTML files. */ (file) => file.endsWith(".html"));
  const parsed = pages.map(/** Lists every footer element one built page renders. */ (file) => ({ file, found: [...parseHTML(readBuilt(site.out, file)).document.querySelectorAll("footer")] }));
  assert.deepEqual(parsed.filter(/** Keeps pages that do not render exactly one footer. */ ({ found }) => found.length !== 1).map(/** Names the page. */ ({ file }) => file), [], "these built pages do not render exactly one footer");
  const footers = parsed.map(/** Takes each page's single footer as HTML and as the text it shows. */ ({ file, found }) => ({ file, html: found[0].outerHTML, text: found[0].textContent }));
  assert.ok(footers.length >= 4, `only ${footers.length} built pages have a footer`);
  const odd = footers.filter(/** Keeps footers that differ from the first page's. */ ({ html }) => html !== footers[0].html).map(/** Names the page. */ ({ file }) => file);
  assert.deepEqual(odd, [], `these pages render a footer that differs from ${footers[0].file}`);
  const anchors = [...parseHTML(`<body>${footers[0].html}</body>`).document.querySelectorAll("a")];
  const hrefs = anchors.map(/** Reads one footer link's address. */ (anchor) => anchor.getAttribute("href"));
  for (const href of ["/about/", "/contact/", "/security-policy/", "/terms/"]) {
    assert.ok(hrefs.includes(href), `the footer has no link to ${href}`);
  }
  assert.equal(hrefs.includes("/blog/"), Boolean(readBuilt(site.out, "blog/index.html")), "the footer's Blog link does not match whether the blog was built");
  for (const anchor of anchors) assert.ok(!anchor.classList.contains("button"), `${anchor.textContent} is styled as a button`);
  // Review finding shown invalid: an exact href set would fail each time a page adds its row to SiteFooter.astro's registry,
  // which that registry invites, and STA-347 asks only that Harbor stay out of the footer.
  // Review finding shown invalid: a failure already prints this one-line footer as `actual`, so quoting the match adds
  // nothing, and the first page stands for all because `odd` above fails on any footer that differs from it.
  assert.doesNotMatch(footers[0].html, /harbor/i, "the footer names or links to Harbor");
  // Inline tags can split the name in the HTML, as `Har<strong>bor</strong>`, so the shown text is searched too.
  assert.doesNotMatch(footers[0].text, /harbor/i, "the footer's text names Harbor");
});

/** Splits a stylesheet into rules: its selector list, cut at commas outside parentheses, and its declarations. */
function styleRules(css) {
  return [...css.matchAll(/([^{}@]+)\{([^{}]*)\}/g)].map(/** Splits one rule's selector list by depth. */ ([, list, body]) => {
    const selectors = [""];
    let depth = 0;
    for (const char of list) {
      if (char === "," && depth === 0) selectors.push("");
      else selectors[selectors.length - 1] += char;
      depth += char === "(" ? 1 : char === ")" ? -1 : 0;
    }
    return { selectors: selectors.map(/** Trims one selector. */ (selector) => selector.trim()), body };
  });
}

/** Rewrites a selector's link states and ::before/::after as `:is(*)`, or as `:not(*)` under an odd number of `:not(`,
 * so it matches a link whenever some state would, as `.footer a:not(:hover)` does a resting link. */
function inSomeState(selector) {
  const state = /^(::?(before|after)\b|:(hover|focus-visible|focus-within|focus|active|visited)\b)/;
  const negated = [];
  let out = "";
  for (let i = 0; i < selector.length; ) {
    const found = state.exec(selector.slice(i));
    if (found) {
      out += !found[2] && negated.filter(Boolean).length % 2 ? ":not(*)" : ":is(*)";
      i += found[0].length;
      continue;
    }
    if (selector[i] === "(") negated.push(out.endsWith(":not"));
    if (selector[i] === ")") negated.pop();
    out += selector[i++];
  }
  return out;
}

/** Splits a rule body into `[property, value]` pairs, lowercased, with comments dropped and `!important` cut. */
function declarations(body) {
  // A `;` ends a declaration only outside quotes and parentheses, so `content: "a;b"` and a `url(data:...;base64,...)` stay whole.
  const texts = [""];
  let depth = 0;
  let quote = "";
  let escaped = false;
  for (const char of body.replace(/\/\*[\s\S]*?\*\//g, "")) {
    if (char === ";" && !depth && !quote) texts.push("");
    else texts[texts.length - 1] += char;
    if (escaped) escaped = false;
    else if (char === "\\") escaped = true;
    else if (quote) quote = char === quote ? "" : quote;
    else if (char === '"' || char === "'") quote = char;
    else depth += char === "(" ? 1 : char === ")" ? -1 : 0;
  }
  return texts.flatMap(/** Cuts one declaration at its first colon. */ (text) => {
    const colon = text.indexOf(":");
    return colon < 0 ? [] : [[text.slice(0, colon).trim().toLowerCase(), text.slice(colon + 1).replace(/!important\s*$/i, "").trim().toLowerCase()]];
  });
}

/** Builds a check for a value that meets `seed` or reads, through `var()` at any depth, a custom property the rules set to such a value. */
function reaching(rules, seed) {
  const assigned = rules.flatMap(/** Lists one rule's declarations. */ ({ body }) => declarations(body)).filter(/** Keeps custom property assignments. */ ([property]) => property.startsWith("--"));
  // Review finding answered: a name counts wherever it is set, so `.button { --bg: var(--button) }` flags a footer `var(--bg)`
  // even where the footer's own scope sets `--bg` plainly. Following the cascade per element would cost far more, and this
  // over-match fails the test, where a miss would let a button style pass.
  const names = new Set();
  const meets = /** Tells whether a value meets `seed` or reads a property found so far. */ (value) => seed(value) || [...value.matchAll(/var\(\s*(--[\w-]+)/g)].some(/** Tells whether one `var()` reads a found property. */ ([, name]) => names.has(name));
  // Each pass adds the properties that read one found before it, until a pass adds none.
  for (let size = -1; size !== names.size; ) {
    size = names.size;
    for (const [property, value] of assigned) if (meets(value)) names.add(property);
  }
  return meets;
}

/** Builds a check for a value that reads a `--button` variable, directly or through custom properties the rules set from one. */
function buttonValue(rules) {
  return reaching(rules, /** Finds a `--button` variable. */ (value) => /var\(\s*--button/.test(value));
}

/** Reads a value as the text it shows: adjacent strings joined, as `"Har" "bor"` shows one word, and CSS escapes such as `\48` decoded. */
function shownText(value) {
  return value.replace(/["']\s*["']/g, "").replace(/\\([\da-f]{1,6})\s?|\\(.)/gi, /** Decodes one escape. */ (_, hex, char) => (hex ? String.fromCodePoint(parseInt(hex, 16)) : char));
}

/** Builds a check for a value that shows Harbor, directly or through custom properties the rules set to one that does. */
function harborValue(rules) {
  return reaching(rules, /** Finds the name in the text a value shows. */ (value) => /harbor/i.test(shownText(value)));
}

/** A zero length, percentage or number, such as `0`, `.0px` or `0%`. */
const ZERO = /^[+-]?(0+\.?0*|\.0+)([a-z]+|%)?$/;

/** Tells whether a color call is fully transparent: its alpha, after `/` or as a fourth argument, is zero. */
function clearColor(call) {
  const args = /^(rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\((.*)\)$/.exec(call)?.[2] ?? "";
  const alpha = args.includes("/") ? args.split("/")[1] : args.split(",")[3];
  return alpha !== undefined && ZERO.test(alpha.trim());
}

/** Tells whether a declaration draws a button's box: a custom property's assignment or a border shorthand that draws no line never does.
 * Otherwise a value `button` accepts does, as does a background, padding, border or border-style value unless each part is a zero length, none or clear. */
function drawsBox([property, value], button) {
  // An assignment renders nothing; `button` follows it to each property that reads it through `var()`.
  if (property.startsWith("--")) return false;
  // Each call, innermost first, becomes one part: `transparent` for a zero-alpha color, else `fn`, so no zero inside it reads as a width.
  let flat = value;
  while (/[\w-]*\([^()]*\)/.test(flat)) flat = flat.replace(/[\w-]*\([^()]*\)/g, /** Reads one call as clear or as drawn. */ (call) => (clearColor(call) ? "transparent" : "fn"));
  const parts = flat.split(/[\s,]+/);
  const shorthand = /^border(-(top|right|bottom|left|block|inline)(-(start|end))?)?$/.test(property);
  // A shorthand draws no line without a line style, which only a `var()` or an inherited or reverted value could still supply.
  const line = /var\(|^(inherit|revert|revert-layer)$/.test(value) || parts.some(/** Finds a style that draws a line. */ (part) => /^(solid|dashed|dotted|double|groove|ridge|inset|outset)$/.test(part));
  if (shorthand && (!line || parts.some(/** Finds a zero width or a none or hidden style. */ (part) => ZERO.test(part) || /^(none|hidden)$/.test(part)))) return false;
  if (button(value)) return true;
  // A border's width or color, or a background's position or size, paints nothing by itself, so only these properties count.
  if (!/^(background(-(color|image))?|padding(-[\w-]+)?|border(-(top|right|bottom|left|block|inline)(-(start|end))?)?(-style)?)$/.test(property)) return false;
  return !parts.every(/** Tells whether one part draws nothing. */ (part) => ZERO.test(part) || /^(none|hidden|transparent|#[\da-f]{3}0|#[\da-f]{6}00)$/.test(part));
}

/** Checks drawsBox on declarations the built styles may not contain: each box it must flag and each reset it must pass. */
test("a footer-link declaration counts as a button's box only when it draws one", () => {
  // `--footer-hover` reaches `--button-fg` through `--footer-link`, set after it, so finding it takes a second pass; `--plain` reaches nothing.
  const button = buttonValue(styleRules(".x { --footer-hover: var(--footer-link) } :root { --footer-link: var(--button-fg) } .y { --plain: red }"));
  const cases = [
    ["background: var(--button)", true],
    ["color: var(--button-text)", true],
    ["color: var(--footer-hover)", true],
    ["border: var(--button-border)", true],
    ["border-style: solid", true],
    ["padding-inline: 8px", true],
    ["background-image: linear-gradient(red, blue)", true],
    ["background: rgba(0, 0, 0, 0.5)", true],
    ["border: 1px solid black", true],
    ["border: 1px solid rgb(0, 0, 0)", true],
    ["border-top: 2px solid hsl(0 0% 0%)", true],
    ["border: inherit", true],
    ["border: initial", false],
    ["--footer-accent: var(--button-text)", false],
    ["color: var(--plain)", false],
    ["border-color: red", false],
    ["border-width: 2px", false],
    ["border: 1px black", false],
    ["background-position: center", false],
    ["background: rgba(0, 0, 0, 0)", false],
    ["background-color: rgb(0 0 0 / 0%)", false],
    ["background: transparent !important", false],
    ["background: transparent /* was var(--button) */", false],
    ["background: #0000", false],
    ["padding: 0 0", false],
    ["border: none", false],
    ["border-bottom: 2px hidden currentColor", false],
    ["border: 0 solid rgb(0, 0, 0)", false],
    ["border: 0 solid var(--button)", false],
    ["border-collapse: collapse", false],
    ["text-decoration: underline", false],
  ];
  for (const [text, box] of cases) assert.equal(drawsBox(declarations(text)[0], button), box, text);
});

/** Checks a rule body splits only at a `;` outside quotes and calls, so no declaration loses the text after one. */
test("a rule body splits into declarations at semicolons outside strings and calls", () => {
  assert.deepEqual(declarations('content: "x;Harbor"; background: url(data:image/png;base64,AA) !important; content: "a\\";b"'), [
    ["content", '"x;harbor"'],
    ["background", "url(data:image/png;base64,aa)"],
    ["content", '"a\\";b"'],
  ]);
});

/** Checks harborValue on values the built styles may not contain: each way a value can show Harbor and each it does not. */
test("a style value names Harbor only when the text it shows does", () => {
  // `--label` reaches `--brand` through a `var()`; `--plain` shows other text.
  const harbor = harborValue(styleRules('.x { --label: var(--brand) } :root { --brand: "Harbor" } .y { --plain: "Built on" }'));
  const cases = [
    ['"Harbor"', true],
    ['"Har" "bor"', true],
    ["'Har' 'bor'", true],
    ['"\\48 arbor"', true],
    ['"\\000048arbor"', true],
    ['"\\48arbor"', false],
    ["var(--label)", true],
    ['"Built on" var(--plain)', false],
    ['"Har" counter(n) "bor"', false],
    ["none", false],
  ];
  for (const [value, named] of cases) assert.equal(harbor(value), named, value);
});

/** Lists `page: selector` for each built rule that reaches, in some state and theme, a footer element it is aimed at, failing on a selector linkedom cannot match.
 * `aimFor(rules)` reads a page's rules and returns `aimed(declarations, footer)`, which picks `footer.links`, `.lineage` (each link and all above it), `.parts` or none. */
function footerReach(aimFor) {
  const css = readAssets(site.out, ".css");
  const sheets = styleRules(css);
  // A theme is a root `data-theme` value the built styles name, which the theme script sets after load.
  const themes = [null, ...new Set([...css.matchAll(/\[data-theme="?([\w-]+)"?\]/g)].map(/** Reads one theme's name. */ ([, theme]) => theme))];
  // Keyframe stops and the pseudo-elements left after `inSomeState` (::selection, ::backdrop) draw no box, add no text and are skipped.
  const skipped = /^(from|to|[\d.]+%)$|::|:(first-line|first-letter)\b/;
  const found = new Set();
  const unread = new Set();
  const pages = readdirSync(site.out, { recursive: true }).filter(/** Keeps the built HTML files. */ (file) => file.endsWith(".html"));
  for (const file of pages) {
    const { document } = parseHTML(readBuilt(site.out, file));
    const inline = styleRules([...document.querySelectorAll("style")].map(/** Reads one inline style block. */ (style) => style.textContent).join("\n"));
    const links = [...document.querySelectorAll("footer a")];
    assert.ok(links.length > 0, `${file} has no footer links to check`);
    const lineage = [...new Set(links.flatMap(/** Lists a footer link and each element above it. */ (link) => {
      const up = [];
      for (let element = link; element; element = element.parentElement) up.push(element);
      return up;
    }))];
    const footer = { links, lineage, parts: [...document.querySelectorAll("footer, footer *")] };
    const rules = [...sheets, ...inline];
    const aimed = aimFor(rules);
    const aims = rules.map(/** Picks the footer elements one rule may not reach. */ ({ selectors, body }) => ({ selectors, at: aimed(declarations(body), footer) })).filter(/** Keeps the rules aimed at some. */ ({ at }) => at.length);
    for (const theme of themes) {
      if (theme) document.documentElement.setAttribute("data-theme", theme);
      else document.documentElement.removeAttribute("data-theme");
      for (const { selectors, at } of aims) {
        for (const selector of selectors) {
          const rest = inSomeState(selector);
          if (skipped.test(rest)) continue;
          try {
            if (at.some(/** Tells whether the selector reaches this footer element. */ (element) => element.matches(rest))) found.add(`${file}: ${selector}`);
          } catch {
            unread.add(selector);
          }
        }
      }
    }
  }
  assert.deepEqual([...unread], [], "these selectors could not be matched against the footer");
  return [...found];
}

/** Checks no built style reaches a footer link, in any state or theme, with a button's box or colors, by matching each selector on every page. */
test("no built style gives a footer link the button styling", () => {
  assert.ok(styleRules(readAssets(site.out, ".css")).some(/** Finds the site's button rule. */ ({ selectors }) => selectors.includes(".button")), "the built styles have no button rule");
  const found = footerReach(/** Follows the page's aliases of the `--button` variables. */ (rules) => {
    const button = buttonValue(rules);
    // `a { color: inherit }` hands a link its ancestors' color, so a rule giving any of them a button color counts too.
    return /** Aims a rule that draws a button's box at the footer links, and at all above them when it sets a button color. */ (declared, footer) => {
      if (!declared.some(/** Tells whether one declaration draws a button's box. */ (declaration) => drawsBox(declaration, button))) return [];
      return declared.some(/** Finds a button text color. */ ([property, value]) => property === "color" && button(value)) ? footer.lineage : footer.links;
    };
  });
  assert.deepEqual(found, [], "these rules give footer links the button styling");
});

/** Checks no built style shows Harbor in the footer as generated content, such as `footer::after { content: "Harbor" }`, which the footer's HTML and text checks cannot see. */
test("no built style names Harbor in the footer", () => {
  const found = footerReach(/** Follows the page's custom properties that name Harbor. */ (rules) => {
    const harbor = harborValue(rules);
    return /** Aims a rule that renders a value naming Harbor at the footer and everything in it. */ (declared, footer) =>
      declared.some(/** Finds a rendered value naming Harbor. */ ([property, value]) => !property.startsWith("--") && harbor(value)) ? footer.parts : [];
  });
  assert.deepEqual(found, [], "these rules name Harbor in the footer");
});

/** Checks every link in the terms page body is styled as a button. */
test("every link in the terms page body is a button, as the UI rule asks", () => {
  const { document } = parseHTML(readBuilt(site.out, "terms/index.html"));
  for (const link of document.querySelectorAll("main a")) {
    assert.ok(link.getAttribute("class")?.split(" ").includes("button"), `${link.textContent} is a text link`);
  }
});

/** Checks the shared stylesheet holds the one body button-link rule. */
test("the body button-link rule lives once, in the shared stylesheet", () => {
  assert.match(readAssets(site.out, ".css"), /\.prose a\.button\{color:var\(--button-fg\);text-decoration:none\}/, "the shared stylesheet has no body button-link rule");
});

/** Checks every internal link on the terms page points at a built page. */
test("every internal link on the terms page points at a page that was built", () => {
  const { document } = parseHTML(readBuilt(site.out, "terms/index.html"));
  for (const link of document.querySelectorAll('a[href^="/"]')) {
    const path = link.getAttribute("href").split(/[?#]/)[0];
    const built = path.endsWith("/") ? `${path.slice(1)}index.html` : path.slice(1);
    assert.ok(readBuilt(site.out, built), `${path} is linked from the terms page but was not built`);
  }
});

/** Checks the terms source takes its mailing address from the brand constant, written once. */
test("the terms page takes its mailing address from the brand constant, written once", () => {
  const terms = readFileSync(new URL("../src/pages/terms.astro", import.meta.url), "utf8");
  const brand = readFileSync(new URL("../src/lib/brand.ts", import.meta.url), "utf8");
  assert.doesNotMatch(terms, /407 Lincoln Rd\./, "terms.astro hardcodes the mailing address instead of MAILING_ADDRESS");
  assert.match(terms, /import \{[^}]*\bMAILING_ADDRESS\b[^}]*\} from "\.\.\/lib\/brand"/, "terms.astro does not import MAILING_ADDRESS from brand");
  assert.match(brand, /export const MAILING_ADDRESS = "407 Lincoln Rd\., Suite 6H PMB 1161, Miami Beach, FL 33139";/, "brand.ts does not define MAILING_ADDRESS");
});

/** Checks the built terms page renders the mailing address in both sections. */
test("the built terms page renders the mailing address in both its sections", () => {
  const address = readFileSync(new URL("../src/lib/brand.ts", import.meta.url), "utf8").match(/export const MAILING_ADDRESS = "([^"]+)";/)?.[1];
  assert.ok(address, "brand.ts does not define MAILING_ADDRESS");
  const { document } = parseHTML(readBuilt(site.out, "terms/index.html"));
  const text = document.querySelector("main").textContent;
  assert.equal(text.split(address).length - 1, 2, "the built terms page does not render the mailing address in both the copyright and contact sections");
});
