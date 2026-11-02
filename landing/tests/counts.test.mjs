// The landing page's counts: the Worker reads the app's ledger row per request, or serves the page as built.
// Test callbacks take no docstring: the test title says what each does.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { landingPage, readCounts } from "../worker/counts.ts";
import worker from "../worker/index.ts";

const SITE = "https://general-environments.ai";
const PAGE = '<div class="counts" data-counts hidden><div><strong data-count="benchmarks"></strong></div>'
  + '<div><strong data-count="tasks"></strong></div><div><strong data-count="harnesses"></strong></div></div>'
  + '<p>fork tasks from <span data-count="benchmarks"></span> open benchmarks</p>';
/** The counts row as `GET /blog/site-counts` returns it. */
const ROW = { benchmarks: 271, tasks: 140046, harnesses: 57, updated_at: "2026-11-02T14:00:00Z" };

/** An env whose assets binding answers the built page and records each request it was given. */
function envWith(overrides = {}) {
  const requests = [];
  return {
    requests,
    env: {
      APP_ORIGIN: "https://dev.general-environments.ai",
      ASSETS: {
        /** Records the request and answers the built landing page. */
        async fetch(request) {
          requests.push(request);
          return new Response(PAGE, { headers: { "content-type": "text/html; charset=utf-8", etag: '"built"' } });
        },
      },
      ...overrides,
    },
  };
}

/** An app stub answering `body` with `status`, recording the URLs it was asked for. */
function appWith(status, body) {
  const urls = [];
  /** Records the URL it was asked for and answers `body` with `status`. */
  const api = async (url) => { urls.push(String(url)); return Response.json(body, { status }); };
  return { urls, api };
}

test("the page is served with the app's counts in every slot and the strip shown", async () => {
  const { env } = envWith();
  const { urls, api } = appWith(200, ROW);
  const res = await landingPage(new Request(`${SITE}/`), env, api);
  assert.deepEqual(urls, ["https://dev.general-environments.ai/api/blog/site-counts"]);
  const html = await res.text();
  assert.doesNotMatch(html, /hidden/);
  assert.match(html, /data-count="benchmarks">271<\/strong>/);
  assert.match(html, /data-count="tasks">140,046</);
  assert.match(html, /data-count="harnesses">57</);
  assert.match(html, /fork tasks from <span data-count="benchmarks">271<\/span>/);
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("etag"), null, "a kept ETag would let the browser keep old numbers");
});

test("the asset is asked for without the browser's conditional headers", async () => {
  const { env, requests } = envWith();
  const request = new Request(`${SITE}/`, { headers: { "if-none-match": '"built"' } });
  await landingPage(request, env, appWith(200, ROW).api);
  assert.equal(requests[0].headers.get("if-none-match"), null);
});

for (const [name, api] of [
  ["the app answers 503", appWith(503, { detail: "down" }).api],
  ["the roster has not been counted yet", appWith(200, { ...ROW, harnesses: null }).api],
  ["a count is not a whole number", appWith(200, { ...ROW, tasks: 1.5 }).api],
  ["the app cannot be reached", async () => { throw new TypeError("network"); }],
]) {
  test(`the page is served as built, strip hidden and no number, when ${name}`, async () => {
    const res = await landingPage(new Request(`${SITE}/`), envWith().env, api);
    assert.equal(await res.text(), PAGE);
  });
}

test("no app origin means no read and the page as built", async () => {
  const { urls, api } = appWith(200, ROW);
  assert.equal(await readCounts({ ASSETS: envWith().env.ASSETS }, api), null);
  assert.deepEqual(urls, []);
});

test("a HEAD request gets the live page's headers and no body", async () => {
  const res = await landingPage(new Request(`${SITE}/`, { method: "HEAD" }), envWith().env, appWith(200, ROW).api);
  assert.equal(res.status, 200);
  assert.equal(await res.text(), "");
});

test("the Worker serves / itself, and wrangler runs it first there", async () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  assert.ok(config.assets.run_worker_first.includes("/"));
  const real = globalThis.fetch;
  globalThis.fetch = appWith(200, ROW).api;
  try {
    const html = await (await worker.fetch(new Request(`${SITE}/`), envWith().env)).text();
    assert.match(html, /data-count="tasks">140,046</);
  } finally {
    globalThis.fetch = real;
  }
});
