// Post states and the publish gate: published posts are public; drafts build only under /blog/drafts/.
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";
import { buildSite, readBuilt } from "./build-fixture.mjs";
import { serializeJsonLd } from "../src/lib/json-ld.ts";

const fixtures = join(dirname(fileURLToPath(import.meta.url)), "fixtures");

/** The page with the text of every script and stylesheet it loads from _astro/, and the chunks those scripts import. */
function scriptsOf(out, html) {
  const loaded = [...html.matchAll(/(?:src|href)="\/(_astro\/[^"]+\.(?:js|css))"/g)].map((m) => readBuilt(out, m[1]) ?? "");
  const chunks = loaded.flatMap((text) => [...text.matchAll(/from\s*"\.\/([^"]+\.js)"/g)].map((m) => readBuilt(out, `_astro/${m[1]}`) ?? ""));
  return [html, ...loaded, ...chunks].join("\n");
}

describe("a post still marked with the removed hidden state", () => {
  const site = buildSite("retired-hidden", "retired-hidden");

  test("fails the build, naming the post", () => {
    assert.notEqual(site.status, 0);
    assert.match(site.log, /secret/);
    assert.match(site.log, /status/);
  });
});

describe("a blog with published posts and drafts", () => {
  const buildStarted = Date.now();
  const site = buildSite("mixed", "mixed", { PUBLIC_GTM_ID: "GTM-BUILD" });

  test("lists only published posts on the index", () => {
    assert.equal(site.status, 0, site.log);
    const index = readBuilt(site.out, "blog/index.html");
    assert.match(index, /Published post/);
    assert.doesNotMatch(index, /Draft post|Harness draft/);
  });

  test("keeps drafts out of the feed and the sitemap", () => {
    const feed = readBuilt(site.out, "blog/rss.xml");
    assert.match(feed, /https:\/\/standardenvs\.com\/blog\/published-post\//);
    assert.doesNotMatch(feed, /draft-post|harness-draft/);
    const sitemap = readBuilt(site.out, "sitemap-0.xml");
    assert.match(sitemap, /\/blog\/published-post\//);
    assert.doesNotMatch(sitemap, /draft/);
  });

  test("builds a draft only under /blog/drafts/, marked and asking not to be indexed", () => {
    assert.equal(readBuilt(site.out, "blog/draft-post/index.html"), null);
    const draft = readBuilt(site.out, "blog/drafts/draft-post/index.html");
    assert.match(draft, /Draft, in progress/);
    assert.match(draft, /<meta name="robots" content="noindex"/);
    assert.doesNotMatch(draft, /rel="canonical"/);
    assert.doesNotMatch(readBuilt(site.out, "blog/published-post/index.html"), /Draft, in progress/);
  });

  /** Checks drafts under the shared Post layout omit both consent controls. */
  test("omits analytics markup on draft articles", () => {
    for (const slug of ["draft-post", "harness-draft"]) {
      const draft = readBuilt(site.out, `blog/drafts/${slug}/index.html`);
      assert.ok(draft, `no draft page for ${slug}`);
      assert.doesNotMatch(draft, /data-analytics-(?:consent|choices)[\s=>]/, slug);
    }
  });

  test("a draft shows the day it was built, not its frontmatter date, and a published post keeps its own", () => {
    // The build may straddle New York midnight, so its day is the start day or today.
    /** The New York calendar day of `ms`, as YYYY-MM-DD. */
    const day = (ms) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date(ms));
    const draft = readBuilt(site.out, "blog/drafts/draft-post/index.html");
    assert.match(draft, new RegExp(`<time datetime="(${day(buildStarted)}|${day(Date.now())})">`));
    assert.doesNotMatch(draft, /2026-10-10|Oct 10, 2026/);
    assert.match(readBuilt(site.out, "blog/published-post/index.html"), /<time datetime="2026-09-20">Sep 20, 2026<\/time>/);
  });

  test("a draft page records its source file's SHA-256 and build commit, and carries the review layer", () => {
    const draft = readBuilt(site.out, "blog/drafts/draft-post/index.html");
    const source = readFileSync(join(fixtures, "mixed", "articles", "draft-post", "index.mdx"));
    assert.match(draft, new RegExp(`<meta name="ge-draft-source" content="${createHash("sha256").update(source).digest("hex")}"`));
    assert.match(draft, /<meta name="ge-build-commit" content="([0-9a-f]{40}|unknown)"/);
    assert.match(draft, /data-review-root data-post="\/blog\/drafts\/draft-post\/"/);
    assert.ok(scriptsOf(site.out, draft).includes("_review/mode"));
  });

  test("the comment gutter takes no prose spacing, so each mark sits level with its block", () => {
    const styles = scriptsOf(site.out, readBuilt(site.out, "blog/drafts/draft-post/index.html"));
    assert.match(styles, /\.prose>\.reviewGutter\{[^}]*margin:0[;}]/);
  });

  test("a published page carries no review layer, script, stylesheet or pin", () => {
    const page = readBuilt(site.out, "blog/published-post/index.html");
    assert.doesNotMatch(page, /data-review-root|ge-draft-source|ge-build-commit|reviewGutter/);
    assert.ok(!scriptsOf(site.out, page).includes("_review/mode"));
  });

  test("a published post has a public comment section, and a draft has none", () => {
    const page = readBuilt(site.out, "blog/published-post/index.html");
    assert.match(page, /data-post-comments data-post="\/blog\/published-post\/"/);
    assert.ok(scriptsOf(site.out, page).includes("/api/blog-comments"));
    assert.doesNotMatch(readBuilt(site.out, "blog/drafts/draft-post/index.html"), /data-post-comments/);
  });

  test("the drafts list carries the reviews index with every post's draft path and status", () => {
    const list = readBuilt(site.out, "blog/drafts/index.html");
    const built = JSON.parse(/data-built-posts>(.*?)<\/script>/s.exec(list)[1]);
    assert.deepEqual(built["/blog/drafts/draft-post/"], { title: "Draft post", status: "draft", href: "/blog/drafts/draft-post/" });
    assert.deepEqual(built["/blog/drafts/published-post/"], { title: "Published post", status: "published", href: "/blog/published-post/" });
    assert.ok(scriptsOf(site.out, list).includes("/blog/drafts/_api/reviews/posts"));
  });

  test("lists every draft at /blog/drafts/, and no public page links there", () => {
    const list = readBuilt(site.out, "blog/drafts/index.html");
    assert.match(list, /href="\/blog\/drafts\/draft-post\/"/);
    assert.match(list, /href="\/blog\/drafts\/harness-draft\/"/);
    assert.match(list, /<meta name="robots" content="noindex"/);
    for (const page of ["index.html", "blog/index.html", "blog/published-post/index.html"]) {
      assert.doesNotMatch(readBuilt(site.out, page), /href="\/blog\/drafts\//, page);
    }
  });

  test("published articles and notes emit valid BlogPosting JSON-LD; drafts and the drafts index omit it", () => {
    const articleDoc = parseHTML(readBuilt(site.out, "blog/published-post/index.html")).document;
    const articleScripts = [...articleDoc.querySelectorAll('script[type="application/ld+json"]')];
    assert.equal(articleScripts.length, 1);
    const article = JSON.parse(articleScripts[0].textContent);
    assert.equal(article["@context"], "https://schema.org");
    assert.equal(article["@type"], "BlogPosting");
    assert.equal(article.headline, "Published post");
    assert.equal(article.description, "A short dek for Published post.");
    assert.equal(article.url, "https://standardenvs.com/blog/published-post/");
    assert.deepEqual(article.mainEntityOfPage, { "@type": "WebPage", "@id": "https://standardenvs.com/blog/published-post/" });
    assert.equal(article.datePublished, "2026-09-20T00:00:00.000Z");
    assert.equal(article.dateModified, "2026-10-02T00:00:00.000Z");
    assert.equal(article.image, "https://standardenvs.com/assets/og-image.png");
    assert.deepEqual(article.author, [{ "@type": "Person", name: "David Bednarczyk" }]);
    assert.equal(article.publisher["@type"], "Organization");
    assert.equal(article.publisher["@id"], "https://standardenvs.com/#organization");

    const noteDoc = parseHTML(readBuilt(site.out, "blog/notes/cache-bug/index.html")).document;
    const noteScripts = [...noteDoc.querySelectorAll('script[type="application/ld+json"]')];
    assert.equal(noteScripts.length, 1);
    const note = JSON.parse(noteScripts[0].textContent);
    assert.equal(note["@type"], "BlogPosting");
    assert.equal(note.headline, "The cache bug");
    assert.equal(note.url, "https://standardenvs.com/blog/notes/cache-bug/");
    assert.equal(note.datePublished, "2026-10-05T00:00:00.000Z");
    assert.equal("dateModified" in note, false);

    for (const path of ["blog/drafts/draft-post/index.html", "blog/drafts/harness-draft/index.html", "blog/drafts/index.html"]) {
      const doc = parseHTML(readBuilt(site.out, path)).document;
      assert.equal(doc.querySelectorAll('script[type="application/ld+json"]').length, 0, `${path} must omit JSON-LD`);
    }

    const escaped = serializeJsonLd({ headline: "</script><script>alert(1)" });
    assert.ok(!escaped.includes("</script>"));
    assert.deepEqual(JSON.parse(escaped), { headline: "</script><script>alert(1)" });
  });
});

describe("a blog with only a draft", () => {
  const site = buildSite("draft-only", "draft-only");

  test("has no public blog, feed or Blog link, but builds the draft", () => {
    assert.equal(site.status, 0, site.log);
    assert.equal(readBuilt(site.out, "blog/index.html"), null);
    assert.equal(readBuilt(site.out, "blog/rss.xml"), null);
    assert.doesNotMatch(readBuilt(site.out, "index.html"), /href="\/blog\/"/);
    assert.doesNotMatch(readBuilt(site.out, "sitemap-0.xml"), /\/blog\//);
    assert.ok(readBuilt(site.out, "blog/drafts/draft-post/index.html"));
  });

  /** Checks the footer on its draft pages leaves out the Blog link, since no public blog was built. */
  test("the footer on its draft pages has no Blog link", () => {
    for (const page of ["blog/drafts/draft-post/index.html", "blog/drafts/index.html"]) {
      const footer = parseHTML(readBuilt(site.out, page)).document.querySelector("footer");
      assert.ok(footer, `${page} has no footer`);
      assert.equal(footer.querySelector('a[href="/blog/"]'), null, `${page} footer links /blog/, which was not built`);
    }
  });

  test("its draft pages link to no feed, since none is built", () => {
    for (const page of ["blog/drafts/draft-post/index.html", "blog/drafts/index.html"]) {
      assert.doesNotMatch(readBuilt(site.out, page), /rss\.xml/, page);
    }
  });
});

describe("a post naming a topic that is not registered", () => {
  const site = buildSite("unknown-topic", "unknown-topic");

  test("fails the build, naming the post and the topic", () => {
    assert.notEqual(site.status, 0);
    assert.match(site.log, /typo/);
    assert.match(site.log, /evalutions/);
  });
});

describe("a chart naming a column its CSV does not have", () => {
  const site = buildSite("bad-chart", "bad-chart");

  test("fails the build, naming the chart and the column", () => {
    assert.notEqual(site.status, 0);
    assert.match(site.log, /"Scores"/);
    assert.match(site.log, /value="scores"/);
  });
});

describe("a bar chart whose max names a column its CSV does not have", () => {
  const site = buildSite("bad-max", "bad-max");

  test("fails the build, naming the max column", () => {
    assert.notEqual(site.status, 0);
    assert.match(site.log, /max="totla"/);
  });
});

describe("a post naming a share image that is not in public/", () => {
  const site = buildSite("missing-og", "missing-og");

  test("fails the build, naming the post and the path", () => {
    assert.notEqual(site.status, 0);
    assert.match(site.log, /no-image/);
    assert.match(site.log, /\/blog\/og\/no-image\.png/);
  });
});
