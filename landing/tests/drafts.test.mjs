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
const SITE = "https://standardenvs.com";

/** An env whose assets binding records what it was asked to serve. */
function envWith(overrides = {}) {
  const served = [];
  return {
    served,
    env: {
      BLOG_DRAFT_SECRET: KEY,
      APP_ORIGIN: "https://dev.standardenvs.com",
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
  assert.equal(res.headers.get("location"), "https://dev.standardenvs.com/blog/draft-access?return=%2Fblog%2Fdrafts%2Fevaluation-refinement-loops%2F");
  assert.equal(res.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.deepEqual(served, []);
});

test("the access page holds no token: the app puts it after the #, which never reaches the server", async () => {
  const { env } = envWith();
  const res = await handleDrafts(get("/blog/drafts/_access?return=%2Fblog%2Fdrafts%2F"), env, at(ISSUED + 60));
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("set-cookie"), null);
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("referrer-policy"), "same-origin");
  assert.equal(res.headers.get("x-robots-tag"), "noindex, nofollow");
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
  assert.equal(res.headers.get("x-robots-tag"), "noindex, nofollow");
  const cookie = res.headers.get("set-cookie");
  assert.match(cookie, new RegExp(`^ge_drafts=${RegExp.escape(TOKEN)};`));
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
  assert.equal(res.headers.get("x-robots-tag"), "noindex, nofollow");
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
    assert.equal(res.headers.get("x-robots-tag"), "noindex, nofollow");
    assert.deepEqual(served, []);
  }
});

test("every /blog/drafts path runs the Worker first and reaches the gate; other paths are plain assets", async () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  assert.ok(config.assets.run_worker_first.includes("/blog/drafts"));
  assert.ok(config.assets.run_worker_first.includes("/blog/drafts/*"));
  assert.equal(config.vars.APP_ORIGIN, "https://dev.standardenvs.com");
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
    assert.equal(res.headers.get("x-robots-tag"), "noindex, nofollow");
  }
  const page = new Request(`${SITE}/blog/drafts/_access`, { headers: { "sec-fetch-site": "cross-site" } });
  const pageRes = await handleDrafts(page, env, at(ISSUED + 60));
  assert.equal(pageRes.status, 200);
  assert.equal(pageRes.headers.get("x-robots-tag"), "noindex, nofollow");
});

test("authenticated draft JSON carries noindex, nofollow without adding it to public routes", async () => {
  const { env } = envWith({
    ASSETS: {
      /** Serves a JSON draft manifest, a stand-in landing page, and 404 for unknown posts. */
      async fetch(request) {
        const path = new URL(request.url).pathname;
        if (path === "/blog/drafts/_review-assets.json") {
          return new Response("[]", { headers: { "content-type": "application/json; charset=utf-8" } });
        }
        if (path === "/") return new Response("<h1>Home</h1>", { headers: { "content-type": "text/html" } });
        return new Response("missing", { status: 404 });
      },
    },
  });
  const jsonRes = await handleDrafts(get("/blog/drafts/_review-assets.json", `ge_drafts=${TOKEN}`), env, at(ISSUED + 60));
  assert.equal(jsonRes.status, 200);
  assert.equal(jsonRes.headers.get("content-type"), "application/json; charset=utf-8");
  assert.equal(jsonRes.headers.get("cache-control"), "private, no-store");
  assert.equal(jsonRes.headers.get("x-robots-tag"), "noindex, nofollow");

  const home = await worker.fetch(get("/"), env);
  assert.equal(home.status, 200);
  assert.equal(home.headers.get("x-robots-tag"), null);

  const comments = await worker.fetch(get("/api/blog-comments?post=/blog/missing/"), env);
  assert.equal(comments.status, 404);
  assert.equal(comments.headers.get("x-robots-tag"), null);
});

test("direct /404, /404/, and /404.html return HTTP 404 while preserving missing-path 404s", async () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  for (const path of ["/404", "/404/", "/404.html"]) {
    assert.ok(config.assets.run_worker_first.includes(path), `run_worker_first missing ${path}`);
  }
  const calls = [];
  const env = envWith({
    ASSETS: {
      /** Records asset requests and answers 200 for /404 or 404 for missing paths. */
      async fetch(request) {
        const path = new URL(request.url).pathname;
        calls.push({ path, method: request.method, ifNoneMatch: request.headers.get("if-none-match") });
        if (path === "/404") {
          return new Response('<meta name="robots" content="noindex"><h1>Page not found</h1>', {
            status: 200,
            headers: { "content-type": "text/html; charset=utf-8" },
          });
        }
        return new Response('<meta name="robots" content="noindex"><h1>Page not found</h1>', {
          status: 404,
          headers: { "content-type": "text/html; charset=utf-8" },
        });
      },
    },
  }).env;

  for (const path of ["/404", "/404/", "/404.html"]) {
    calls.length = 0;
    const req = new Request(`${SITE}${path}`, { headers: { "if-none-match": '"old-200"' } });
    const res = await worker.fetch(req, env);
    assert.equal(res.status, 404, path);
    assert.match(await res.text(), /<meta name="robots" content="noindex">/, path);
    assert.deepEqual(calls, [{ path: "/404", method: "GET", ifNoneMatch: null }], path);

    calls.length = 0;
    const head = await worker.fetch(new Request(`${SITE}${path}`, { method: "HEAD" }), env);
    assert.equal(head.status, 404, `HEAD ${path}`);
    assert.equal(await head.text(), "", `HEAD ${path}`);
    assert.deepEqual(calls, [{ path: "/404", method: "HEAD", ifNoneMatch: null }], `HEAD ${path}`);
  }

  calls.length = 0;
  const missing = await worker.fetch(get("/this-does-not-exist"), env);
  assert.equal(missing.status, 404);
  assert.match(await missing.text(), /<meta name="robots" content="noindex">/);
  assert.deepEqual(calls, [{ path: "/this-does-not-exist", method: "GET", ifNoneMatch: null }]);
});
