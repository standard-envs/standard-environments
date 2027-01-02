// Index, topic pages, feed, article and lab-note pages, built from fixture content.
import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { describe, test } from "node:test";
import { pathToFileURL } from "node:url";
import { parseHTML } from "linkedom";
import { buildSite, readAssets, readBuilt } from "./build-fixture.mjs";
import { styleRules } from "./footer-style.mjs";

/** Counts non-overlapping matches of a pattern in text. */
const count = (text, pattern) => (text.match(new RegExp(pattern, "g")) ?? []).length;

let sortRuns = 0;
/** Runs the article's built SortTables module, with the chunk it imports, against *globals* (document, observers), as the browser does. */
async function runSortTables(out, globals) {
  // It shares data-table.ts with the Benchmarks page, so the build emits it as a module rather than inlining it.
  const src = readBuilt(out, "blog/evaluation-refinement-loops/index.html").match(/<script type="module" src="\/(_astro\/SortTables[^"]+)"/)?.[1];
  assert.ok(src, "the article loads SortTables");
  // Node has no frames, so a refit deferred to the next one runs at once.
  globals = { requestAnimationFrame: (callback) => callback(0), ...globals };
  const saved = Object.fromEntries(Object.keys(globals).map((name) => [name, globalThis[name]]));
  Object.assign(globalThis, globals);
  try {
    await import(`${pathToFileURL(join(out, src)).href}?run=${sortRuns++}`);
  } finally {
    Object.assign(globalThis, saved);
  }
}

/** A ResizeObserver or MutationObserver that never fires, for a script whose layout the test does not model. */
class IdleObserver {
  /** Accepts a target and does nothing. */
  observe() {}
}

/** A ResizeObserver that calls its callback as soon as it observes, as a browser does for a new target. */
class FitObserver {
  /** Keeps the callback to run on observe. */
  constructor(callback) {
    this.callback = callback;
  }

  /** Runs the callback at once. */
  observe() {
    this.callback();
  }
}

/** A DataTable as production writes it: the Table component's focusable region around a table of one-cell rows, with linkedom given the row collections a browser has. */
function dataTableDom(values, rows) {
  const body = values.map((n) => `<tr><td>${n}</td></tr>`).join("");
  const { window, document } = parseHTML(
    `<div class="dataTable tableFade" data-rows="${rows}"><div class="tableWrap" role="region" aria-label="Scrollable table" tabindex="0"><table><thead><tr><th>N</th></tr></thead><tbody>${body}</tbody></table></div></div>`,
  );
  const table = document.querySelector("table");
  for (const tr of table.querySelectorAll("tr")) Object.defineProperty(tr, "cells", { get: () => [...tr.children] });
  for (const part of table.querySelectorAll("thead, tbody")) Object.defineProperty(part, "rows", { get: () => [...part.children] });
  Object.defineProperty(table, "tHead", { get: () => table.querySelector("thead") });
  Object.defineProperty(table, "tBodies", { get: () => [table.querySelector("tbody")] });
  return { window, document, table, wrap: document.querySelector(".tableWrap") };
}

describe("theme and header", () => {
  const site = buildSite("theme-mixed", "mixed");

  test("the theme script runs in the head before any stylesheet", () => {
    assert.equal(site.status, 0, site.log);
    const html = readBuilt(site.out, "index.html");
    const script = html.indexOf('localStorage.getItem("ge-theme")');
    const css = html.search(/<link rel="stylesheet"|<style/);
    assert.ok(script > 0 && script < html.indexOf("</head>"), "theme script missing from head");
    assert.ok(css === -1 || script < css, "stylesheet loads before the theme script");
  });

  test("light is the default and dark applies only when chosen in the toggle", () => {
    const css = readAssets(site.out, ".css");
    assert.doesNotMatch(css, /prefers-color-scheme/, "the device setting switches the theme");
    assert.match(css, /\.astro-code,\s*\.astro-code span\s*\{\s*color:\s*var\(--shiki-light\)/, "code blocks start in dark syntax colors");
    assert.match(css, /\[data-theme=["']?dark["']?\]\s*\.astro-code[^{]*\{\s*color:\s*var\(--shiki-dark\)/, "dark code colors do not follow the toggle");
    const html = readBuilt(site.out, "index.html");
    assert.doesNotMatch(html, /data-icon="system"/, "the toggle still offers System");
    assert.match(html, /data-theme-toggle[^>]* aria-label="Switch to dark mode"/, "the icon toggle has no accessible name");
    assert.match(html, /localStorage\.getItem\("ge-theme"\)==="dark"/, "the head script applies a stored light choice instead of dark");
    assert.doesNotMatch(html, /class="themeLabel"/, "the toggle shows a text label");
    const scripts = readAssets(site.out, ".js");
    assert.match(html + scripts, /meta\[name=(\\?["'])theme-color\1\]/, "the toggle leaves the browser bar's color behind");
  });

  test("the contact form's spam check follows the page's theme, not the device", () => {
    process.env.TURNSTILE_SITE_KEY = "1x00000000000000000000AA";
    try {
      const keyed = buildSite("theme-turnstile", "mixed");
      assert.equal(keyed.status, 0, keyed.log);
      const html = readBuilt(keyed.out, "contact/index.html");
      assert.doesNotMatch(html, /data-theme="auto"/);
      assert.doesNotMatch(html, /class="cf-turnstile"/, "Turnstile renders the widget itself, so its ID is unknown");
      const scripts = readAssets(keyed.out, ".js");
      const code = html + scripts;
      assert.match(code, /dispatchEvent\(new CustomEvent\(["'`]ge-theme["'`]/, "the toggle announces no theme change");
      const listener = code.match(/addEventListener\(["'`]ge-theme["'`],\s*([\w$]+)\)/)?.[1];
      assert.ok(listener, "nothing listens for a theme change");
      const body = code.match(new RegExp(`function ${RegExp.escape(listener)}\\(\\)\\{[^}]*`))?.[0] ?? "";
      assert.match(body, /\.render\(/, "the spam check keeps its old theme after a toggle");
      assert.match(body, /["'`]dark["'`]\s*\?\s*["'`]dark["'`]\s*:\s*["'`]light["'`]/, "the spam check renders dark on the light default");
      assert.match(body, /closest\(["'`]details:not\(\[open\]\)["'`]\)/, "the spam check renders inside a folded form");
      assert.match(code, /closest\(["'`]details["'`]\)\?\.addEventListener\(["'`]toggle["'`]/, "a folded form never renders its spam check when opened");
      assert.match(code, /render=explicit/, "the form does not render the spam check itself");
    } finally {
      delete process.env.TURNSTILE_SITE_KEY;
    }
  });

  test("section links work from the landing page and from blog pages", () => {
    for (const page of ["index.html", "blog/published-post/index.html"]) {
      const html = readBuilt(site.out, page);
      assert.match(html, /href="\/#how"/, page);
      assert.match(html, /href="\/about\/"/, page);
      assert.match(html, /href="\/#access"/, page);
      assert.match(html, /href="\/contact\/"/, page);
    }
  });

  /** Checks the home link uses the shared app mark. */
  function checkBrandMark() {
    for (const path of ["index.html", "blog/published-post/index.html"]) {
      const { document } = parseHTML(readBuilt(site.out, path));
      const home = document.querySelector('a[aria-label="Standard Environments home"]');
      assert.equal(home?.getAttribute("href"), "/", path);
      assert.equal(home?.querySelector("img")?.getAttribute("src"), "/favicon.svg", path);
      assert.equal(home?.querySelector("img")?.getAttribute("alt"), "", path);
    }
  }
  test("the GE mark is part of the home link on the landing and blog pages", checkBrandMark);
});

describe("index, topics and feed", () => {
  const mixed = buildSite("index-mixed", "mixed");

  test("a topic used only by drafts gets no page or link", () => {
    assert.equal(mixed.status, 0, mixed.log);
    assert.equal(readBuilt(mixed.out, "blog/topics/harnesses/index.html"), null);
    assert.doesNotMatch(readBuilt(mixed.out, "blog/index.html"), /\/blog\/topics\/harnesses\//);
    const draftOnly = buildSite("index-draft-only", "draft-only");
    assert.equal(readBuilt(draftOnly.out, "blog/topics/evaluations/index.html"), null);
  });

  /** Checks the lead entry, feed discovery and responsive artwork in the built index. */
  function checkLeadArticle() {
    const html = readBuilt(mixed.out, "blog/index.html");
    assert.equal(count(html, 'href="/blog/lead-post/"'), 1);
    assert.equal(count(html, 'href="/blog/published-post/"'), 1);
    assert.doesNotMatch(html, /<a\b[^>]*href="\/blog\/rss\.xml"/);
    const { document } = parseHTML(html);
    assert.ok(document.querySelector('link[rel="alternate"][type="application/rss+xml"][href="/blog/rss.xml"]'), "the feed remains discoverable");
    const artwork = document.querySelector(".lead img.landscape");
    assert.equal(artwork?.getAttribute("alt"), "");
    assert.notEqual(artwork?.getAttribute("loading"), "lazy");
    assert.match(artwork?.getAttribute("srcset") ?? "", /480w.*960w.*1440w/);
    assert.match(artwork?.getAttribute("sizes") ?? "", /max-width:\s*850px.*100vw.*520px/);
    for (const width of [480, 960, 1440]) {
      assert.ok(readBuilt(mixed.out, `assets/blog-agent-path-${width}.webp`), `the ${width}px artwork is built`);
    }
  }
  test("the blog index shows one lead entry, discoverable feed and responsive artwork", checkLeadArticle);

  test("a post with two revisions shows Updated with the later date; one with none shows no mark", () => {
    const html = readBuilt(mixed.out, "blog/index.html");
    const card = html.slice(html.indexOf('href="/blog/published-post/"'));
    assert.match(card.slice(0, 1500), /Updated <time datetime="2026-10-02">Oct 2, 2026<\/time>/);
    const lead = html.slice(html.indexOf('class="lead"'), html.indexOf('href="/blog/published-post/"'));
    assert.doesNotMatch(lead, /Updated/);
  });

  test("feed items carry absolute canonical links and every kind of post", () => {
    const feed = readBuilt(mixed.out, "blog/rss.xml");
    assert.match(feed, /<link>https:\/\/standardenvs\.com\/blog\/notes\/cache-bug\/<\/link>/);
    assert.match(feed, /<link>https:\/\/standardenvs\.com\/blog\/published-post\/<\/link>/);
  });

  test("a notes-only blog leads with the newest note and renders no empty article section", () => {
    const site = buildSite("index-notes-only", "notes-only");
    assert.equal(site.status, 0, site.log);
    const html = readBuilt(site.out, "blog/index.html");
    assert.ok(html.indexOf("Second note") < html.indexOf("First note"), "newest note should lead");
    assert.doesNotMatch(html, /id="articles-heading"/);
    assert.equal(count(html, 'href="/blog/notes/second-note/"'), 1);
  });

  test("two published posts sharing a topic are listed on its page newest first", () => {
    const site = buildSite("index-series", "series");
    const html = readBuilt(site.out, "blog/topics/evaluations/index.html");
    assert.ok(html, "topic page missing");
    const order = ["Part three", "Part two", "Part one"].map((t) => html.indexOf(t));
    assert.deepEqual([...order].sort((a, b) => a - b), order);
    assert.ok(order[2] > 0);
  });
});

describe("article and lab note pages", () => {
  const site = buildSite("pages-features", "features");

  test("five sections get a table of contents whose links resolve; three get none", () => {
    assert.equal(site.status, 0, site.log);
    const five = readBuilt(site.out, "blog/five-sections/index.html");
    const toc = five.slice(five.indexOf('class="toc"'), five.indexOf("</nav>", five.indexOf('class="toc"')));
    const links = [...toc.matchAll(/href="#([^"]+)"/g)].map((m) => m[1]);
    assert.equal(links.length, 7);
    for (const id of links) assert.match(five, new RegExp(`<h[23] id="${id}"`));
    assert.doesNotMatch(readBuilt(site.out, "blog/three-sections/index.html"), /class="toc"/);
  });

  test("a section's sub-headings nest under it in the table of contents, and deeper ones stay out", () => {
    const five = readBuilt(site.out, "blog/five-sections/index.html");
    const toc = five.slice(five.indexOf('class="toc"'), five.indexOf("</nav>", five.indexOf('class="toc"')));
    assert.match(toc, /href="#section-2"[^>]*>Section 2<\/a>\s*<button[^>]*>\s*<svg[^>]*>[\s\S]*?<\/svg>\s*<\/button>\s*<ol[^>]*>\s*<li[^>]*><a href="#part-a"[^>]*>Part A<\/a><\/li>\s*<li[^>]*><a href="#part-b"[^>]*>Part B<\/a><\/li>\s*<\/ol>/);
    assert.doesNotMatch(toc, /href="#deep-detail"/);
  });

  test("a section's sub-headings start collapsed behind a toggle, and a section without any gets none", () => {
    const five = readBuilt(site.out, "blog/five-sections/index.html");
    const toc = five.slice(five.indexOf('class="toc"'), five.indexOf("</nav>", five.indexOf('class="toc"')));
    assert.match(toc, /href="#section-2"[^>]*>Section 2<\/a>\s*<button[^>]*aria-expanded="false"[^>]*>\s*<svg[^>]*>[\s\S]*?<\/svg>\s*<\/button>\s*<ol[^>]*hidden/);
    assert.equal([...toc.matchAll(/<button/g)].length, 1);
    // Without its script a toggle could do nothing, so it renders hidden and the script shows it.
    assert.match(toc, /<button[^>]*class="tocToggle"[^>]*\shidden[\s>]/);
    // A list id could equal some heading's slug; the toggle finds its list as the next element instead.
    assert.doesNotMatch(toc, /<ol[^>]*\sid=/);
    // Without the script the lists cannot be opened, so a no-script page shows them all.
    const css = readAssets(site.out, ".css");
    assert.match(css, /@media\s*\(scripting:\s*none\)\s*\{[^}]*\.toc ol\[hidden\][^}]*display:\s*grid/);
  });

  test("a post has canonical, og:image and twitter:card tags, using its own image when it names one", () => {
    const own = readBuilt(site.out, "blog/five-sections/index.html");
    assert.match(own, /<link rel="canonical" href="https:\/\/standardenvs\.com\/blog\/five-sections\/"/);
    assert.match(own, /<meta property="og:image" content="https:\/\/standardenvs\.com\/assets\/evaluation-landscape\.webp"/);
    assert.match(own, /<meta name="twitter:card" content="summary_large_image"/);
    assert.match(readBuilt(site.out, "blog/three-sections/index.html"), /og:image" content="https:\/\/standardenvs\.com\/assets\/og-image\.png"/);
  });

  test("a chart labels every CSV row and its figure has a caption, a name and a data table", () => {
    const html = readBuilt(site.out, "blog/chart-post/index.html");
    for (const model of ["alpha", "beta", "gamma"]) assert.match(html, new RegExp(`<span class="rowLabel"[^>]*>${model}</span>`));
    assert.match(html, /<figure class="figure" aria-labelledby="(fig-[^"]+)"/);
    const id = html.match(/aria-labelledby="(fig-[^"]+)"/)[1];
    assert.match(html, new RegExp(`<figcaption id="${id}"[^>]*>\\s*Scores for three models`));
    assert.match(html, /role="img" aria-label="Beta scores highest"/);
    assert.match(html, /<summary>Data table<\/summary>/);
  });

  test("a scatter chart without series still draws a marker for every row", () => {
    const html = readBuilt(site.out, "blog/chart-post/index.html");
    assert.equal(count(html, 'class="point" data-series="0"'), 3);
    assert.doesNotMatch(html, /data-series="-1"/);
  });

  test("tables scroll inside a keyboard-reachable region and code blocks carry a copy button", () => {
    const html = readBuilt(site.out, "blog/chart-post/index.html");
    assert.match(html, /<div class="tableWrap" role="region" aria-label="Scrollable table" tabindex="0">\s*<table/);
    assert.match(html, /<div class="codeBlock">\s*<pre[^>]*class="astro-code/);
    assert.match(html, /data-copy hidden>Copy<\/button>/);
    const { document } = parseHTML(html);
    const blocks = [...document.querySelectorAll(".codeBlock")];
    // The shell fence is a terminal; the toml fence is a file and stays a plain block.
    assert.deepEqual(blocks.map((block) => [block.querySelector("pre")?.getAttribute("data-language"), block.classList.contains("terminal")]), [["sh", true], ["toml", false]]);
    for (const block of blocks) assert.equal(block.querySelector("button[data-copy]")?.textContent, "Copy", "the copy hook left a block");
  });

  test("a lab note has its own page and canonical URL, and no table of contents", () => {
    const html = readBuilt(site.out, "blog/notes/quick-result/index.html");
    assert.ok(html, "note page missing");
    assert.match(html, /<link rel="canonical" href="https:\/\/standardenvs\.com\/blog\/notes\/quick-result\/"/);
    assert.doesNotMatch(html, /class="toc"/);
  });

  /** Checks post actions and the absence of a visible RSS link. */
  function checkPostActions() {
    const html = readBuilt(site.out, "blog/three-sections/index.html");
    const end = html.slice(html.indexOf('class="endBlock"'));
    for (const href of ["/contact/", "/#how", "https://dev.standardenvs.com/auth/sign-in"]) assert.ok(end.includes(`href="${href}"`), href);
    assert.doesNotMatch(html, /<a\b[^>]*href="\/blog\/rss\.xml"/);
  }
  test("every post ends with the contact, workflow and sign-in links", checkPostActions);

  test("a post in a series links its previous and next parts", () => {
    const series = buildSite("pages-series", "series");
    const html = readBuilt(series.out, "blog/part-two/index.html");
    assert.match(html, /href="\/blog\/part-one\/" rel="prev"/);
    assert.match(html, /href="\/blog\/part-three\/" rel="next"/);
  });
});

describe("a series with a published first part and draft later parts", () => {
  const site = buildSite("draft-series", "draft-series");

  test("a draft part links its published and draft neighbours", () => {
    assert.equal(site.status, 0, site.log);
    const html = readBuilt(site.out, "blog/drafts/part-two/index.html");
    assert.match(html, /href="\/blog\/part-one\/" rel="prev"/);
    assert.match(html, /href="\/blog\/drafts\/part-three\/" rel="next"/);
  });

  test("the published part links no draft", () => {
    assert.doesNotMatch(readBuilt(site.out, "blog/part-one/index.html"), /\/blog\/drafts\//);
  });
});

describe("a lab note newer than every article, in a series with one", () => {
  const site = buildSite("newest-note", "newest-note");

  test("the newest post leads the index, even when it is a lab note", () => {
    assert.equal(site.status, 0, site.log);
    const lead = readBuilt(site.out, "blog/index.html").match(/<article class="lead">[\s\S]*?<\/article>/)[0];
    assert.match(lead, /href="\/blog\/notes\/newer-note\/"/);
  });

  test("a feed item links to the post's own page", () => {
    const rss = readBuilt(site.out, "blog/rss.xml");
    assert.match(rss, /<link>https:\/\/standardenvs\.com\/blog\/older-article\/<\/link>/);
  });

  test("a byline with two authors separates them", () => {
    const note = readBuilt(site.out, "blog/notes/newer-note/index.html");
    assert.match(note, /Founder, Standard Environments<\/span>; <span><strong>Ada Guest<\/strong>/);
  });

  test("a lab note in a series links to its other parts", () => {
    const note = readBuilt(site.out, "blog/notes/newer-note/index.html");
    assert.match(note, /class="seriesNav"/);
    assert.match(note, /<a href="\/blog\/older-article\/" rel="prev">/);
  });
});

describe("the first article", () => {
  const site = buildSite("real-article");

  test("is published on the blog, in its index and feed, with no draft page", () => {
    assert.equal(site.status, 0, site.log);
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    assert.ok(page, "the public article is built");
    assert.doesNotMatch(page, /Draft, in progress|name="robots" content="noindex/);
    assert.match(page, /<link rel="canonical" href="https:\/\/standardenvs\.com\/blog\/evaluation-refinement-loops\/"/);
    assert.match(page, /<meta property="og:image" content="https:\/\/standardenvs\.com\/blog\/og\/evaluation-refinement-loops\.png"/);
    assert.ok(readBuilt(site.out, "blog/og/evaluation-refinement-loops.png"), "the article share image is built");
    assert.equal(readBuilt(site.out, "blog/drafts/evaluation-refinement-loops/index.html"), null);
    assert.match(readBuilt(site.out, "blog/index.html"), /href="\/blog\/evaluation-refinement-loops\/"/);
    assert.match(readBuilt(site.out, "blog/rss.xml"), /https:\/\/standardenvs\.com\/blog\/evaluation-refinement-loops\//);
    assert.match(readBuilt(site.out, "index.html"), /href="\/blog\/"/);
  });

  /** Checks the article dates its benchmark figure and links the homepage count inline. */
  test("dates its benchmark figure and links the homepage count inline", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    assert.match(page, /258 open-source benchmarks as of Oct 30, 2026[^<]*The <a href="\/">homepage<\/a> shows the current benchmark count\./);
    assert.doesNotMatch(page, /<a class="button" href="\/">homepage<\/a>/);
  });

  /** Checks that button rules exclude post-body links but still apply to site actions. */
  test("button styles do not apply to post prose links", () => {
    assert.equal(site.status, 0, site.log);
    const { document } = parseHTML(readBuilt(site.out, "blog/evaluation-refinement-loops/index.html"));
    const link = [...document.querySelectorAll('.post .prose a[href="/"]')].find(/** Finds the homepage link in the post body. */ (a) => a.textContent === "homepage");
    assert.ok(link);
    link.classList.add("button");
    const action = document.querySelector(".header a.button");
    assert.ok(action);
    const policy = parseHTML(readBuilt(site.out, "security-policy/index.html")).document.querySelector(".post .prose a");
    assert.ok(policy);
    policy.classList.add("button");
    const selectors = styleRules(readAssets(site.out, ".css"))
      .filter(/** Keeps rules that paint a button color or background. */ ({ body }) => /(?:background|color)\s*:\s*var\(--button(?:-fg|-hover)?\)/.test(body))
      .flatMap(/** Expands each rule into its selectors. */ ({ selectors: list }) => list)
      .filter(/** Keeps selectors that name the button class. */ (selector) => selector.includes(".button"))
      .map(/** Drops hover and focus states so the base selector can match. */ (selector) => selector.replace(/:hover|:focus-visible/g, ""));
    assert.ok(selectors.length, "the built CSS has button rules");
    assert.equal(selectors.some(/** Checks whether a button rule matches the post link. */ (selector) => link.matches(selector)), false, "post prose link receives button styles");
    assert.equal(selectors.some(/** Checks whether a button rule matches the header action. */ (selector) => action.matches(selector)), true, "header action lost button styles");
    assert.equal(selectors.some(/** Checks whether a button rule matches the policy page prose link. */ (selector) => policy.matches(selector)), true, "a prose link outside blog posts lost button styles");
  });

  test("lists every built /_astro/ file under the drafts gate, for the Worker to keep when the draft is shared", () => {
    const listed = JSON.parse(readBuilt(site.out, "blog/drafts/_review-assets.json"));
    const built = readdirSync(join(site.out, "_astro"), { recursive: true, withFileTypes: true }).filter((e) => e.isFile())
      .map((e) => `_astro/${relative(join(site.out, "_astro"), join(e.parentPath, e.name)).split(sep).join("/")}`).sort();
    assert.ok(built.length > 0);
    assert.deepEqual(listed, built);
    assert.equal(readBuilt(site.out, "review-assets.json"), null, "no public copy of the list");
  });

  test("keeps its section headings, its tables and its twenty-two figures, four app screenshots and one diagram", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    for (const h of ["Building the code review pipeline", "Turning it into a CI pipeline", "Building evals", "Part 1: by hand", "Part 2: on the platform", "Part 3: testing what Part 2 found", "Part 4: refining the harness", "Group 1: the answer-key benchmark", "Group 2: the judge benchmark", "The loop", "Reproduce it", "How the numbers are computed", "About Standard Environments"]) {
      assert.ok(page.includes(`>${h.replaceAll("&", "&amp;")}<`), h);
    }
    assert.equal(count(page, '<div class="tableWrap" role="region" aria-label="Scrollable table"'), 19);
    assert.equal(count(page, '<figure class="figure"'), 22);
    for (const name of ["app-leaderboard-group1", "app-task-imports", "app-group-editor", "app-ge-d02-runs", "diagram-se-toml-loop"]) {
      assert.match(page, new RegExp(`<a href="/_astro/${name}\\.[\\w-]+\\.png"><img src="/_astro/${name}\\.[\\w-]+\\.png" width="\\d+" height="\\d+" alt="[^"]{40,}"`), name);
    }
    assert.doesNotMatch(page, /Open items before publishing/);
  });

  test("The article's Plot charts ship as build-time SVG at every card width, with every log-axis tick labelled", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    assert.equal(count(page, '<div class="chart chartPlot"'), 13);
    for (const width of [320, 560, 760, 960]) assert.equal(count(page, `<div class="plotRender w${width}"[^>]*><svg`), 13, `w${width}`);
    // Plot's log scale blanks the 0.5 and 5 tick labels on its own; charts.ts draws them as text.
    const cost = page.slice(page.indexOf("Haiku and Luna hold the frontier"));
    const wide = cost.slice(cost.indexOf('class="plotRender w960"'), cost.indexOf("</svg>", cost.indexOf('class="plotRender w960"')));
    for (const tick of ["$0.25", "$0.5", "$1", "$2", "$5", "$10", "$20", "$40"]) assert.ok(wide.includes(`>${tick}</text>`), tick);
  });

  test("only the tables an author wraps in DataTable sort and colour their costs", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    assert.equal(count(page, '<div class="dataTable tableFade" data-rows="10"><div class="tableWrap"'), 10);
    assert.ok(page.indexOf('<div class="dataTable tableFade"') > page.indexOf(">Part 1: by hand<"), "the Metric table above Part 1 stays plain");
  });

  test("a data table longer than its row count scrolls inside its frame under a pinned header", () => {
    const css = readAssets(site.out, ".css");
    assert.match(css, /(^|[}\s,])\.tableWrap\.scrolls\s*\{[^}]*overflow-y:\s*auto/);
    assert.match(css, /(^|[}\s,])\.tableWrap\.scrolls thead th\s*\{[^}]*position:\s*sticky/);
  });

  test("sorting a scrolled data table returns its frame to the top", async () => {
    const { window, document, wrap } = dataTableDom([3, 1, 2], 2);
    await runSortTables(site.out, { document, ResizeObserver: IdleObserver, MutationObserver: IdleObserver });
    wrap.scrollTop = 120;
    document.querySelector(".sortButton").dispatchEvent(new window.Event("click"));
    assert.deepEqual([...document.querySelectorAll("td")].map((td) => td.textContent), ["1", "2", "3"]);
    assert.equal(wrap.scrollTop, 0);
  });

  test("a data table prints whole, and the fade stays above the horizontal scrollbar", () => {
    const css = readAssets(site.out, ".css");
    assert.match(css, /@media print[^{]*\{[^@]*\.tableWrap[^{}]*\{[^}]*max-height:\s*none/);
    assert.match(css, /\.tableFade:has\(>\s*\.tableWrap\.scrolls:not\(\.atEnd\)\):after\s*\{[^}]*var\(--bar/);
  });

  test("the frame cap makes room for a horizontal scrollbar that the cap itself creates", async () => {
    const { document, table, wrap } = dataTableDom([1, 2, 3], 2);
    // A browser lays the scrollbar out only once the cap is set: 2px of borders always, 15px of bar after the cap.
    for (const el of table.querySelectorAll("thead, tr")) Object.defineProperty(el, "offsetHeight", { value: 30 });
    Object.defineProperty(wrap, "offsetHeight", { value: 300 });
    Object.defineProperty(wrap, "clientHeight", { get: () => (wrap.style.maxHeight ? 283 : 298) });
    await runSortTables(site.out, { document, ResizeObserver: FitObserver, MutationObserver: IdleObserver });
    assert.equal(wrap.style.maxHeight, "106px", "30 header + 2 rows of 30 + 15 bar + 1");
    assert.equal(document.querySelector(".dataTable").style.getPropertyValue("--bar"), "15px");
  });

  test("a data table wider than its frame marks its right edge until it is scrolled to the end", async () => {
    const { window, document, wrap } = dataTableDom([1, 2, 3], 10);
    Object.defineProperty(wrap, "scrollWidth", { value: 900 });
    Object.defineProperty(wrap, "clientWidth", { value: 600 });
    wrap.scrollLeft = 0;
    await runSortTables(site.out, { document, ResizeObserver: FitObserver, MutationObserver: IdleObserver });
    assert.ok(wrap.classList.contains("scrollsX"));
    assert.equal(wrap.classList.contains("atRight"), false);
    wrap.scrollLeft = 300;
    wrap.dispatchEvent(new window.Event("scroll"));
    assert.ok(wrap.classList.contains("atRight"), "scrolled to the end, the right fade turns off");
    const css = readAssets(site.out, ".css");
    // The Analysis bars frame shares this fade rule, so the build merges both frames into one `:has()`.
    assert.match(css, /\.tableFade:has\(>\s*\.tableWrap\.scrollsX:not\(\.atRight\),\s*>\s*\.barFrame\.scrollsX:not\(\.atRight,\s*\[hidden\]\)\):before\s*\{[^}]*pointer-events:\s*none/);
  });

  test("a data table watches its frame as well as its table, so a narrower window refreshes the edge marks", async () => {
    const { document, table, wrap } = dataTableDom([1, 2, 3], 10);
    const watched = [];
    /** A ResizeObserver that records what it is asked to watch. */
    class RecordObserver {
      /** Records the target. */
      observe(target) {
        watched.push(target);
      }
    }
    await runSortTables(site.out, { document, ResizeObserver: RecordObserver, MutationObserver: IdleObserver });
    assert.ok(watched.includes(table));
    assert.ok(watched.includes(wrap), "a table at its narrowest stops resizing while its frame keeps shrinking");
  });

  test("the scroll fade is an overlay, so no mask clips the frame's keyboard focus ring", () => {
    const css = readAssets(site.out, ".css");
    assert.doesNotMatch(css, /\.tableWrap[^{}]*\{[^}]*mask-image/);
    assert.match(css, /\.tableFade:has\(>\s*\.tableWrap\.scrolls:not\(\.atEnd\)\):after\s*\{[^}]*pointer-events:\s*none/);
  });

  test("side notes render as labelled asides with their markdown", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    const start = page.lastIndexOf('<aside class="postAside"', page.indexOf(">A perfect review</p>"));
    const note = page.slice(start, page.indexOf("</aside>", start));
    assert.match(note, /<p class="postAsideTitle"[^>]*>A perfect review<\/p>/);
    assert.match(note, /<code>ge-d02<\/code>/);
  });

  test("the TL;DR and the terms open from closed dropdowns, the TL;DR before the intro", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    const folds = [...page.matchAll(/<details class="postAside postAsideFold"[^>]*>\s*<summary class="postAsideTitle"[^>]*>([^<]+)<\/summary>([\s\S]*?)<\/details>/g)];
    assert.deepEqual(folds.map((fold) => fold[1]), ["TL;DR", "Terms used here"]);
    const intro = page.indexOf("Standard Environments (SE) is the application");
    assert.ok(intro > folds[0].index, "the introduction follows the TL;DR");
    assert.match(folds[0][2], /<strong>Price does not predict quality\.<\/strong>/);
    assert.match(folds[1][2], /<strong>Task:<\/strong>/);
  });

  test("the first context study highlights the harness tools baseline", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    const { document } = parseHTML(page);
    const chart = document.querySelector('[aria-label="Study 1: known issues found"]');
    const highlighted = [...chart.querySelectorAll(".barRow[data-highlight] .rowLabel")];
    assert.deepEqual(highlighted.map((label) => label.textContent), ["Harness tools only"]);
  });

  test("the second context study uses a short zero tick on its interval axis", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    const { document } = parseHTML(page);
    const chart = document.querySelector('[aria-label="Study 2: F1 change against harness tools only, 95% interval"]');
    assert.deepEqual([...chart.querySelectorAll(".tick")].map((tick) => tick.textContent), ["−0.2", "−0.1", "0", "+0.1", "+0.2"]);
  });

  test("the math appendix is linked from the reading guide and Part 2, and its anchors resolve", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    for (const id of ["how-the-numbers-are-computed", "part-2-the-interval-on-each-run-group"]) {
      assert.match(page, new RegExp(`id="${id}"`), id);
      assert.match(page, new RegExp(`href="#${id}"`), id);
    }
  });

  test("chart values round half up, matching the article's tables", () => {
    const page = readBuilt(site.out, "blog/evaluation-refinement-loops/index.html");
    const judge = page.slice(page.indexOf("The judge rates two of the six"));
    assert.equal(count(judge.slice(0, 4000), '<span class="rowValue"[^>]*>0.43</span>'), 2);
    assert.match(judge.slice(0, 4000), /<span class="rowValue"[^>]*>0.18<\/span>/);
  });
});
