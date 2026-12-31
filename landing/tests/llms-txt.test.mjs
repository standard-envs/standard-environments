// Unit tests for generated llms.txt rendering and build-time benchmark count parsing.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fetchBenchmarkCount, parseBenchmarkCount, renderLlmsTxt } from "../src/lib/llms.ts";

const BASE_ENTRIES = [
  {
    slug: "quickstart",
    title: "Quickstart: Install, Connect, and Run Your First Evaluation",
    description: "Install the CLI, connect your account, and launch your first run.",
  },
  {
    slug: "billing",
    title: "Billing, Prepaid Credit, Usage, and Compute Charges",
    description: "How compute, outbound data, and model calls are billed.",
  },
  {
    slug: "example-guide",
    title: "Example Guide",
    description: "Example description.",
  },
];

const BASE_INPUT = {
  siteName: "Standard Environments",
  siteOrigin: "https://standardenvs.com",
  appOrigin: "https://dev.standardenvs.com",
  entries: BASE_ENTRIES,
  setupSlug: "quickstart",
  hasBlog: true,
};

/** Checks that entries supplied from docs_public.json appear automatically with Setup separated from Public guides. */
test("renderLlmsTxt lists setup once and renders public guide entries dynamically", () => {
  const text = renderLlmsTxt({ ...BASE_INPUT, benchmarkCount: 306 });
  assert.ok(text.startsWith("# Standard Environments\n"));
  assert.equal(text.split("https://dev.standardenvs.com/docs/quickstart").length - 1, 1);
  assert.ok(text.includes("## Setup\n\n- [Quickstart: Install, Connect, and Run Your First Evaluation](https://dev.standardenvs.com/docs/quickstart): Install the CLI, connect your account, and launch your first run."));
  assert.ok(text.includes("- [Example Guide](https://dev.standardenvs.com/docs/example-guide): Example description."));
  assert.ok(text.includes("The catalog lists 306 open benchmarks (as of the latest site build)."));
  assert.match(text, /Use My benchmarks to create a private suite/);
  assert.match(text, /Package teams launched with start[.]sh count on private custom benchmarks/);
  assert.match(text, /Dataset boards, live published benchmarks, and campaigns require model-locked seat grants and a separate grader/);
  assert.match(text, /Package teams also need matching gateway routes, no saved launcher logins, and no nonempty launcher values outside reviewed judge selectors/);
  assert.match(text, /Neither the original nor replacement judge may share a seat's login/);
  assert.doesNotMatch(text, /Package teams do not rank there/);
  assert.doesNotMatch(text, /Author tasks in the browser/);
  assert.ok(text.includes("[CLI reference](https://standardenvs.com/docs/cli/)"));
  assert.ok(text.includes("[Blog](https://standardenvs.com/blog/)"));
  assert.ok(text.includes("[Blog RSS feed](https://standardenvs.com/blog/rss.xml)"));
  assert.ok(text.includes("create an explicit task org under Settings → Task orgs before uploading a new task under another `org/name`, or omit the org to publish under your own user ID"));
  assert.doesNotMatch(text, /settings-admin|settings-billing-organizations|settings-people-usage|se push.*private history|llms-full\.txt/i);
});

/** Checks that the summary separates team rankings from optional individual scores. */
test("renderLlmsTxt describes individual seat scores", () => {
  const text = renderLlmsTxt(BASE_INPUT);
  assert.match(text, /Team graders can optionally declare individual seat scores alongside the team's net reward/);
  assert.match(text, /The trial's Team table and Analyze's Member Breakdown and By Role show seat scores/);
  assert.match(text, /Inactive seats show not used, and all-inactive aggregates show not used rather than 0/);
  assert.match(text, /Leaderboards rank teams by net score, not individual agents/);
});

/** Checks that benchmarkCount null or undefined omits the catalog count line completely. */
test("renderLlmsTxt omits the benchmark count line when unavailable", () => {
  const text = renderLlmsTxt({ ...BASE_INPUT, benchmarkCount: null });
  assert.doesNotMatch(text, /open benchmark/i);
  assert.doesNotMatch(text, /latest site build/i);
});

/** Checks that the billing summary describes the card popup and its checkout fallback. */
test("renderLlmsTxt describes credit top-ups", () => {
  const text = renderLlmsTxt(BASE_INPUT);
  assert.match(text, /When payments are available/);
  assert.match(text, /Pay with a credit card/);
  assert.match(text, /popup/);
  assert.match(text, /Stripe Checkout/);
});

/** Checks that hasBlog=false omits Blog and RSS feed links while keeping other public pages. */
test("renderLlmsTxt omits blog links when no post is published", () => {
  const text = renderLlmsTxt({ ...BASE_INPUT, hasBlog: false, benchmarkCount: 1 });
  assert.ok(text.includes("The catalog lists 1 open benchmark (as of the latest site build)."));
  assert.doesNotMatch(text, /\/blog\//);
  assert.ok(text.includes("[Privacy](https://standardenvs.com/privacy/)"));
});

/** Checks that stock harbor run claims keep their fork-exception qualification. */
test("renderLlmsTxt qualifies every stock harbor run claim", () => {
  const text = renderLlmsTxt(BASE_INPUT);
  const claims = text.match(/stock `harbor run`[^.]*\./g) ?? [];
  assert.ok(claims.length > 0);
  for (const claim of claims) {
    assert.match(claim, /, unless it relies on a change the platform has made to Harbor\.$/);
  }
});

/** Checks that parseBenchmarkCount reads only valid whole numbers from the homepage benchmarks slot. */
test("parseBenchmarkCount parses formatted counts and rejects missing or malformed slots", () => {
  assert.equal(parseBenchmarkCount('<div role="listitem"><strong data-count="benchmarks">306</strong><span>open benchmarks</span></div>'), 306);
  assert.equal(parseBenchmarkCount('<strong class="n" data-count="benchmarks">1,234</strong>'), 1234);
  assert.equal(parseBenchmarkCount('<strong data-count="benchmarks">0</strong>'), 0);
  assert.equal(parseBenchmarkCount('<strong data-count="benchmarks"></strong>'), null);
  assert.equal(parseBenchmarkCount('<strong data-count="benchmarks">1,,234</strong>'), null);
  assert.equal(parseBenchmarkCount('<span data-count="tasks">183,375</span>'), null);
  assert.equal(parseBenchmarkCount("<html><body>no slot</body></html>"), null);
});

/** Checks that fetchBenchmarkCount returns the parsed number on 200 HTML and null on any failure. */
test("fetchBenchmarkCount returns the count on 200 HTML and fails open on errors", async () => {
  const ok = await fetchBenchmarkCount("https://standardenvs.com", async (url, init) => {
    assert.equal(url, "https://standardenvs.com/");
    assert.ok(init?.signal);
    return new Response('<strong data-count="benchmarks">412</strong>', {
      status: 200,
      headers: { "content-type": "text/html; charset=utf-8" },
    });
  });
  assert.equal(ok, 412);

  const notFound = await fetchBenchmarkCount("https://standardenvs.com", async () => new Response("nope", { status: 404 }));
  assert.equal(notFound, null);

  const partial = await fetchBenchmarkCount("https://standardenvs.com", async () => new Response('<strong data-count="benchmarks">412</strong>', {
    status: 206,
    headers: { "content-type": "text/html; charset=utf-8" },
  }));
  assert.equal(partial, null);

  const nonHtml = await fetchBenchmarkCount("https://standardenvs.com", async () => new Response('<strong data-count="benchmarks">412</strong>', {
    status: 200,
    headers: { "content-type": "application/json" },
  }));
  assert.equal(nonHtml, null);

  const boom = await fetchBenchmarkCount("https://standardenvs.com", async () => {
    throw new Error("network down");
  });
  assert.equal(boom, null);
});
