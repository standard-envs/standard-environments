// Post states and the publish gate: hidden stays local, drafts and published posts go public.
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";
import { buildSite, readBuilt } from "./build-fixture.mjs";

describe("a blog with only hidden posts", () => {
  const site = buildSite("hidden-only", "hidden-only");

  test("builds without a blog, feed or Blog link", () => {
    assert.equal(site.status, 0, site.log);
    assert.equal(existsSync(join(site.out, "blog")), false);
    assert.doesNotMatch(readBuilt(site.out, "index.html"), /href="\/blog\/"/);
    assert.doesNotMatch(readBuilt(site.out, "sitemap-0.xml"), /\/blog\//);
  });
});

describe("a blog with published, draft and hidden posts", () => {
  const site = buildSite("mixed", "mixed");

  test("lists the published and draft posts on the index and omits the hidden one", () => {
    assert.equal(site.status, 0, site.log);
    const index = readBuilt(site.out, "blog/index.html");
    assert.match(index, /Published post/);
    assert.match(index, /Draft post/);
    assert.doesNotMatch(index, /Hidden post/);
  });

  test("carries the same posts in the feed and the sitemap", () => {
    const feed = readBuilt(site.out, "blog/rss.xml");
    assert.match(feed, /https:\/\/general-environments\.ai\/blog\/published-post\//);
    assert.match(feed, /https:\/\/general-environments\.ai\/blog\/draft-post\//);
    assert.doesNotMatch(feed, /hidden-post/);
    const sitemap = readBuilt(site.out, "sitemap-0.xml");
    assert.match(sitemap, /\/blog\/draft-post\//);
    assert.doesNotMatch(sitemap, /hidden-post/);
  });

  test("marks the draft and never builds the hidden post's page", () => {
    assert.match(readBuilt(site.out, "blog/draft-post/index.html"), /Draft, in progress/);
    assert.doesNotMatch(readBuilt(site.out, "blog/published-post/index.html"), /Draft, in progress/);
    assert.equal(readBuilt(site.out, "blog/hidden-post/index.html"), null);
  });
});

describe("a blog with only a draft", () => {
  const site = buildSite("draft-only", "draft-only");

  test("goes public with the index and the Blog link", () => {
    assert.equal(site.status, 0, site.log);
    assert.ok(readBuilt(site.out, "blog/index.html"));
    assert.match(readBuilt(site.out, "index.html"), /href="\/blog\/"/);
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
