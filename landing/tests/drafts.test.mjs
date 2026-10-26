// The /blog/drafts/ gate: an app-issued token, kept as a cookie, opens drafts; nothing else does.
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";
import worker from "../worker/index.ts";
import { handleDrafts } from "../worker/drafts.ts";

// Minted by ge_api.services.blog_drafts.issue_token for dev-admin with this key.
const KEY = "worker-test-key-that-is-at-least-32-bytes";
const TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJkZXYtYWRtaW4iLCJhdWQiOiJnZS1ibG9nLWRyYWZ0cyIsImlzcyI6ImdlLWFwaSIsImlhdCI6MTc5MjYwMjg3OSwiZXhwIjoxNzkyNjQ2MDc5LCJqdGkiOiIxM2VjM2NiNy1hYTMyLTRmYTgtYWMxZC0zYTM1NjNhZTlmYTAifQ.pXVgv88zQQ8Avn5v0EFlkRbTt_tcgkBeCLMG8QmRQgM";
const ISSUED = 1792602879;
const EXPIRES = 1792646079;
const SITE = "https://general-environments.ai";

/** An env whose assets binding records what it was asked to serve. */
function envWith(overrides = {}) {
  const served = [];
  return {
    served,
    env: {
      BLOG_DRAFT_SECRET: KEY,
      APP_ORIGIN: "https://dev.general-environments.ai",
      ASSETS: {
        /** Records the path it was asked for and answers a stand-in draft page. */
        async fetch(request) { served.push(new URL(request.url).pathname); return new Response("draft page", { headers: { "content-type": "text/html" } }); } },
      ...overrides,
    },
  };
}

/** A clock frozen at `seconds` since the epoch, in the milliseconds Date.now returns. */
const at = (seconds) => () => seconds * 1000;
/** A GET to `path` on the public site, with `cookie` as its Cookie header when given. */
const get = (path, cookie) => new Request(`${SITE}${path}`, { headers: cookie ? { cookie } : {} });
/** The access page's form POST of `token` to `path`, as the browser sends it from `site`. */
const post = (path, token, site = "same-origin") =>
  new Request(`${SITE}${path}`, { method: "POST", body: new URLSearchParams({ t: token }), headers: { "sec-fetch-site": site } });

test("a draft request with no cookie is sent to the app to sign in, and nothing is served", async () => {
  const { env, served } = envWith();
  const res = await handleDrafts(get("/blog/drafts/evaluation-refinement-loops/"), env, at(ISSUED + 60));
  assert.equal(res.status, 302);
  assert.equal(res.headers.get("location"), "https://dev.general-environments.ai/blog/draft-access?return=%2Fblog%2Fdrafts%2Fevaluation-refinement-loops%2F");
  assert.deepEqual(served, []);
});

test("the access page holds no token: the app puts it after the #, which never reaches the server", async () => {
  const { env } = envWith();
  const res = await handleDrafts(get("/blog/drafts/_access?return=%2Fblog%2Fdrafts%2F"), env, at(ISSUED + 60));
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("set-cookie"), null);
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("referrer-policy"), "same-origin");
  const page = await res.text();
  assert.match(page, /<form method="post"/);
  assert.match(page, /location\.hash/);
  assert.match(page, /history\.replaceState/);
});

test("posting the token sets a scoped, HttpOnly cookie that lasts until the token expires, then returns to the draft", async () => {
  const { env } = envWith();
  const res = await handleDrafts(post("/blog/drafts/_access?return=%2Fblog%2Fdrafts%2Fnotes%2Fa%2F", TOKEN), env, at(ISSUED + 60));
  assert.equal(res.status, 303);
  assert.equal(res.headers.get("location"), "/blog/drafts/notes/a/");
  const cookie = res.headers.get("set-cookie");
  assert.match(cookie, new RegExp(`^ge_drafts=${TOKEN.replace(/\./g, "\\.")};`));
  for (const part of ["Path=/blog/drafts", "HttpOnly", "Secure", "SameSite=Lax", `Max-Age=${EXPIRES - ISSUED - 60}`]) assert.ok(cookie.includes(part), part);
});

test("a token in the query string is ignored, so it is never a working link to log", async () => {
  const { env } = envWith();
  const res = await handleDrafts(get(`/blog/drafts/_access?t=${TOKEN}&return=%2Fblog%2Fdrafts%2F`), env, at(ISSUED + 60));
  assert.equal(res.headers.get("set-cookie"), null);
});

test("a valid cookie serves the draft privately", async () => {
  const { env, served } = envWith();
  const res = await handleDrafts(get("/blog/drafts/", `ge_drafts=${TOKEN}`), env, at(ISSUED + 60));
  assert.equal(res.status, 200);
  assert.deepEqual(served, ["/blog/drafts/"]);
  assert.equal(res.headers.get("cache-control"), "private, no-store");
});

test("an expired, tampered or wrong-key token opens nothing", async () => {
  const [head, body] = TOKEN.split(".");
  for (const [token, now, env] of [
    [TOKEN, EXPIRES + 1, envWith().env],
    [`${head}.${body}.AAAA${TOKEN.split(".")[2].slice(4)}`, ISSUED + 60, envWith().env],
    [TOKEN, ISSUED + 60, envWith({ BLOG_DRAFT_SECRET: "another-key-that-is-at-least-32-bytes!!" }).env],
  ]) {
    const res = await handleDrafts(get("/blog/drafts/x/", `ge_drafts=${token}`), env, at(now));
    assert.equal(res.status, 302, token);
    const access = await handleDrafts(post("/blog/drafts/_access?return=%2Fblog%2Fdrafts%2F", token), env, at(now));
    assert.equal(access.status, 403);
    assert.equal(access.headers.get("set-cookie"), null);
  }
});

test("the access link only returns to a draft path", async () => {
  const { env } = envWith();
  for (const target of ["https://evil.example/", "//evil.example/", "/contact/", "/blog/drafts/../../x"]) {
    const res = await handleDrafts(post(`/blog/drafts/_access?return=${encodeURIComponent(target)}`, TOKEN), env, at(ISSUED + 60));
    assert.equal(res.headers.get("location"), "/blog/drafts/", target);
  }
});

test("without a secret or app origin, drafts say they are not switched on", async () => {
  for (const overrides of [{ BLOG_DRAFT_SECRET: "" }, { APP_ORIGIN: "" }]) {
    const { env, served } = envWith(overrides);
    const res = await handleDrafts(get("/blog/drafts/x/", `ge_drafts=${TOKEN}`), env, at(ISSUED + 60));
    assert.equal(res.status, 503);
    assert.deepEqual(served, []);
  }
});

test("every /blog/drafts path runs the Worker first and reaches the gate; other paths are plain assets", async () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  assert.ok(config.assets.run_worker_first.includes("/blog/drafts"));
  assert.ok(config.assets.run_worker_first.includes("/blog/drafts/*"));
  assert.equal(config.vars.APP_ORIGIN, "https://dev.general-environments.ai");
  for (const path of ["/blog/drafts", "/blog/drafts/", "/blog/drafts/notes/a/"]) {
    const { env, served } = envWith();
    const res = await worker.fetch(get(path), env);
    assert.equal(res.status, 302, path);
    assert.deepEqual(served, [], path);
  }
  const { env, served } = envWith();
  assert.equal((await worker.fetch(get("/blog/"), env)).status, 200);
  assert.deepEqual(served, ["/blog/"]);
});

test("an access POST from another site is refused and sets no cookie; reading the page is untouched", async () => {
  const { env } = envWith();
  for (const site of ["cross-site", "same-site", "none"]) {
    const res = await handleDrafts(post("/blog/drafts/_access?return=%2Fblog%2Fdrafts%2F", TOKEN, site), env, at(ISSUED + 60));
    assert.equal(res.status, 403, site);
    assert.equal(res.headers.get("set-cookie"), null);
  }
  const page = new Request(`${SITE}/blog/drafts/_access`, { headers: { "sec-fetch-site": "cross-site" } });
  assert.equal((await handleDrafts(page, env, at(ISSUED + 60))).status, 200);
});

test("an /_astro file a later deploy dropped comes from the kept builds; any other miss is the 404 page", async () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  assert.deepEqual(config.r2_buckets, [{ binding: "REVIEW_BUILDS", bucket_name: "ge-blog-review-builds" }]);
  const kept = {
    /** The one file an earlier shared build kept. */
    async get(key) { return key === "_astro/review-page.D8kT2mQa.js" ? { body: new Response("old chunk").body, httpMetadata: { contentType: "text/javascript" } } : null; },
  };
  const missing = { async fetch() { return new Response("not found", { status: 404 }); } };
  const { env } = envWith({ REVIEW_BUILDS: kept, ASSETS: missing });
  const old = await worker.fetch(get("/_astro/review-page.D8kT2mQa.js"), env);
  assert.equal(old.status, 200);
  assert.equal(old.headers.get("content-type"), "text/javascript");
  assert.equal(old.headers.get("cache-control"), "public, max-age=31536000, immutable");
  assert.equal(await old.text(), "old chunk");
  assert.equal((await worker.fetch(get("/_astro/never-kept.js"), env)).status, 404);
  assert.equal((await worker.fetch(get("/blog/missing/"), env)).status, 404);
});
