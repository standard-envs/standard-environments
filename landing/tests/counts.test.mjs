// The landing page's counts: the Worker reads the KV key the API writes, or serves the page as built.
// Test callbacks take no docstring: the test title says what each does.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { landingPage, readCounts } from "../worker/counts.ts";
import worker from "../worker/index.ts";

const SITE = "https://standardenvs.com";
const PAGE = '<div class="counts" data-counts hidden><div><strong data-count="benchmarks"></strong></div>'
  + '<div><strong data-count="tasks"></strong></div><div><strong data-count="harnesses"></strong></div></div>'
  + '<p data-as-of></p>'
  + '<p>fork tasks from <span data-count="benchmarks"></span> open benchmarks</p>';
/** The `site-counts` value as the API writes it (`SiteCountsOut`). */
const ROW = { benchmarks: 271, tasks: 140046, harnesses: 57, updated_at: "2026-11-02T14:00:00Z" };

/** A KV binding holding `value` under `site-counts`, recording each key and type it was asked for. */
function kvWith(value) {
  const reads = [];
  return {
    reads,
    /** Records the read and answers the stored value, or null for any other key. */
    async get(key, type) {
      reads.push([key, type]);
      if (value instanceof Error) throw value;
      return key === "site-counts" ? value : null;
    },
  };
}

/** An env whose assets binding answers the built page and records each request it was given. */
function envWith(counts = kvWith(ROW)) {
  const requests = [];
  return {
    requests,
    counts,
    env: {
      ASSETS: {
        /** Records the request and answers the built landing page. */
        async fetch(request) {
          requests.push(request);
          return new Response(PAGE, { headers: { "content-type": "text/html; charset=utf-8", etag: '"built"' } });
        },
      },
      COUNTS: counts,
    },
  };
}

/** Runs `body` with a global fetch that fails the test if anything calls the app. */
async function withoutFetch(body) {
  const real = globalThis.fetch;
  globalThis.fetch = async (url) => assert.fail(`the page called ${url}`);
  try {
    return await body();
  } finally {
    globalThis.fetch = real;
  }
}

test("the page is served with the stored counts in every slot and the strip shown", async () => {
  const { env, counts } = envWith();
  const res = await withoutFetch(() => landingPage(new Request(`${SITE}/`), env));
  assert.deepEqual(counts.reads, [["site-counts", "json"]]);
  const html = await res.text();
  assert.doesNotMatch(html, /hidden/);
  assert.match(html, /data-count="benchmarks">271<\/strong>/);
  assert.match(html, /data-count="tasks">140,046</);
  assert.match(html, /data-count="harnesses">57</);
  assert.match(html, /fork tasks from <span data-count="benchmarks">271<\/span>/);
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("etag"), null, "a kept ETag would let the browser keep old numbers");
});

/** Checks the as-of slot shows the UTC day of the API's own microsecond timestamp, formatted as `As of Nov 28, 2026`. */
test("the as-of slot shows the UTC day the stored counts last moved, from the API's own timestamp format", async () => {
  const stored = kvWith({ ...ROW, updated_at: "2026-11-28T17:56:56.621720Z" });
  const res = await landingPage(new Request(`${SITE}/`), envWith(stored).env);
  assert.match(await res.text(), /<p data-as-of>As of Nov 28, 2026<\/p>/);
});

/** Checks a real leap day in the stored date is shown as written, not rolled into March. */
test("the as-of slot keeps a February 29 that exists", async () => {
  const res = await landingPage(new Request(`${SITE}/`), envWith(kvWith({ ...ROW, updated_at: "2028-02-29T09:00:00Z" })).env);
  assert.match(await res.text(), /<p data-as-of>As of Feb 29, 2028<\/p>/);
});

for (const [name, updated_at] of [
  ["is missing", undefined],
  ["is empty", ""],
  ["is not a date", "last tuesday"],
  ["is a bare number that Date reads as a year or month", "5"],
  ["is not text", 1764352616],
  ["names a day February lacks, which Date would roll into March", "2026-02-31T00:00:00Z"],
  ["names a February 29 in a year that is not a leap year", "2026-02-29T12:00:00+00:00"],
  ["has a real day but a time that is not a time, which Date reads as Invalid Date", "2026-11-28Tnot-a-time"],
]) {
  /** Checks a stored date that cannot be read leaves the as-of slot empty and the counts shown. */
  test(`the counts still show and the as-of slot stays empty when the stored date ${name}`, async () => {
    const res = await landingPage(new Request(`${SITE}/`), envWith(kvWith({ ...ROW, updated_at })).env);
    const html = await res.text();
    assert.match(html, /data-count="tasks">140,046</);
    assert.doesNotMatch(html, /hidden/);
    assert.match(html, /<p data-as-of><\/p>/);
  });
}

test("the asset is asked for without the browser's conditional headers", async () => {
  const { env, requests } = envWith();
  const request = new Request(`${SITE}/`, { headers: { "if-none-match": '"built"' } });
  await landingPage(request, env);
  assert.equal(requests[0].headers.get("if-none-match"), null);
});

for (const [name, counts] of [
  ["nothing has been stored yet", kvWith(null)],
  ["the roster has not been counted yet", kvWith({ ...ROW, harnesses: null })],
  ["a count is not a whole number", kvWith({ ...ROW, tasks: 1.5 })],
  ["the KV read fails", kvWith(new TypeError("kv unavailable"))],
]) {
  test(`the page is served as built, strip hidden and no number, when ${name}`, async () => {
    const res = await landingPage(new Request(`${SITE}/`), envWith(counts).env);
    assert.equal(await res.text(), PAGE);
  });
}

test("no KV binding means the page as built", async () => {
  assert.equal(await readCounts({ ASSETS: envWith().env.ASSETS }), null);
});

test("a HEAD request gets the live page's headers and no body", async () => {
  const res = await landingPage(new Request(`${SITE}/`, { method: "HEAD" }), envWith().env);
  assert.equal(res.status, 200);
  assert.equal(await res.text(), "");
});

test("the Worker serves / from the COUNTS binding, and wrangler runs it first there", async () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  assert.ok(config.assets.run_worker_first.includes("/"));
  assert.deepEqual(config.kv_namespaces.map((namespace) => namespace.binding), ["COUNTS"]);
  const html = await withoutFetch(async () => (await worker.fetch(new Request(`${SITE}/`), envWith().env)).text());
  assert.match(html, /data-count="tasks">140,046</);
});
