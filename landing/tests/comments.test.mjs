// Public comments at the Worker: a read or a post is passed on only for a published post page this
// build has, and a post is signed by the Worker for that post and nothing else.
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { test } from "node:test";
import { handleComments } from "../worker/comments.ts";

const KEY = "worker-test-key-that-is-at-least-32-bytes";
const SITE = "https://general-environments.ai";
const APP = "https://dev.general-environments.ai";
// A published post's href as src/lib/posts.ts toPost writes it.
const POST = "/blog/evaluation-refinement-loops/";

/** An env with the given built pages, and an API stub that records calls. */
function setup(pages = [POST, "/blog/drafts/x/"], secret = KEY) {
  const calls = [];
  const env = {
    BLOG_DRAFT_SECRET: secret,
    APP_ORIGIN: APP,
    ASSETS: {
      /** Answers a page for a built path and the 404 page otherwise. */
      async fetch(request) { return new Response("", { status: pages.includes(new URL(request.url).pathname) ? 200 : 404 }); },
    },
  };
  /** Records the call and answers with an empty list. */
  const api = async (url, init) => {
    calls.push({ url: String(url), method: init.method, headers: init.headers, body: init.body ? await new Response(init.body).text() : undefined });
    return Response.json([]);
  };
  /** Runs the Worker's comment handler on `request` against this env and stub. */
  const run = (request) => handleComments(request, env, api);
  return { calls, run };
}

/** A comment POST to the Worker carrying `body` and any extra `headers`. */
const posting = (body, headers = {}) => new Request(`${SITE}/api/blog-comments`, { method: "POST", headers: { "content-type": "application/json", "cf-connecting-ip": "192.0.2.1", ...headers }, body });

test("a read goes to the app's bridge with its query and no credential", async () => {
  const { run, calls } = setup();
  const response = await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}`, { headers: { cookie: "ge_drafts=x" } }));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.deepEqual(calls.map((c) => [c.method, c.url]), [["GET", `${APP}/api/blog/comments?post=${encodeURIComponent(POST)}`]]);
  assert.equal(calls[0].headers.authorization, undefined);
  assert.equal(calls[0].headers.cookie, undefined);
});

/** The claims of an HS256 token after checking its signature with `key`. */
function claimsOf(token, key) {
  const [head, body, signature] = token.split(".");
  assert.equal(createHmac("sha256", key).update(`${head}.${body}`).digest("base64url"), signature);
  return JSON.parse(Buffer.from(body, "base64url").toString());
}

test("a comment on a built, published post is passed on unchanged, signed for that post only", async () => {
  const { run, calls } = setup();
  const body = JSON.stringify({ post: POST, name: "Ada", body: "Nice." });
  assert.equal((await run(posting(body, { authorization: "Bearer stolen" }))).status, 200);
  assert.equal(calls[0].url, `${APP}/api/blog/comments`);
  assert.equal(calls[0].body, body);
  const [scheme, token] = calls[0].headers.authorization.split(" ");
  assert.equal(scheme, "Bearer");
  const claims = claimsOf(token, KEY);
  assert.equal(claims.iss, "ge-blog-worker");
  assert.equal(claims.aud, "ge-blog-comment");
  assert.equal(claims.post, POST);
  assert.equal(claims.exp - claims.iat, 60);
});

test("a comment on a post with a non-ASCII slug is passed on, signed for the slug as written", async () => {
  const post = "/blog/café/";
  const { run, calls } = setup([new URL(post, SITE).pathname]);
  assert.equal((await run(posting(JSON.stringify({ post, body: "Hi" })))).status, 200);
  assert.equal(claimsOf(calls[0].headers.authorization.split(" ")[1], KEY).post, post);
});

test("with no secret a comment is not passed on, and reads still are", async () => {
  const { run, calls } = setup(undefined, "");
  assert.equal((await run(posting(JSON.stringify({ post: POST, body: "Hi" })))).status, 503);
  assert.equal((await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}`))).status, 200);
  assert.deepEqual(calls.map((c) => c.method), ["GET"]);
});

test("a comment on a draft, a missing page, a dot segment, an escape or unreadable JSON is refused before the app", async () => {
  // The landing page and the blog index are built too, so a path that normalizes to them is a real case.
  const { run, calls } = setup([POST, "/blog/drafts/x/", "/", "/blog/"]);
  // URL parsing turns a backslash into a slash and drops a tab, so these name the draft and the landing page.
  for (const post of ["/blog/drafts/x/", "/blog/never-built/", "/contact/", "/blog/../", "/blog/notes/./", "/blog/%2e%2e/", "/blog/drafts%2Fx/", "/blog/a\\..\\drafts\\x/", "/blog/a\\..\\..\\/", "/blog/dr\tafts\\x/"]) {
    assert.equal((await run(posting(JSON.stringify({ post, body: "Hi" })))).status, 404, post);
  }
  assert.equal((await run(posting("{not json"))).status, 400);
  assert.equal((await run(new Request(`${SITE}/api/blog-comments`, { method: "DELETE" }))).status, 405);
  assert.deepEqual(calls, []);
});

test("a read for a post this build does not publish is refused before the app", async () => {
  const { run, calls } = setup();
  for (const post of ["/blog/renamed-or-unpublished/", "/blog/drafts/x/", "/blog/a/../b/", ""]) {
    const response = await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(post)}`));
    assert.equal(response.status, 404, post);
  }
  assert.deepEqual(calls, []);
});

test("oversize comment streams are cancelled before buffering the body or reaching the app", async () => {
  const { run, calls } = setup();
  let cancelled = false;
  let pulls = 0;
  const body = new ReadableStream({
    pull(controller) { pulls += 1; if (pulls > 3) controller.close(); else controller.enqueue(new Uint8Array(32 * 1024)); },
    cancel() { cancelled = true; },
  }, { highWaterMark: 0 });
  const request = new Request(`${SITE}/api/blog-comments`, {
    method: "POST", headers: { "content-type": "application/json", "content-length": "1", "cf-connecting-ip": "192.0.2.1" }, body, duplex: "half",
  });
  assert.equal((await run(request)).status, 413);
  assert.equal(cancelled, true);
  assert.equal(pulls, 3);
  assert.deepEqual(calls, []);
});

test("missing Cloudflare client identity refuses writes without forwarding a spoofed identity", async () => {
  const { run, calls } = setup();
  const response = await run(posting(JSON.stringify({ post: POST, body: "Hello" }), { "cf-connecting-ip": "", "x-forwarded-for": "192.0.2.2" }));
  assert.equal(response.status, 503);
  assert.deepEqual(calls, []);
});

test("client quota keys are edge-derived, stable per address, signed and hide raw addresses", async () => {
  const { run, calls } = setup();
  const body = JSON.stringify({ post: POST, body: "Hi", client: "forged" });
  await run(posting(body, { "x-forwarded-for": "192.0.2.99" }));
  await run(posting(body));
  await run(posting(body, { "cf-connecting-ip": "192.0.2.2" }));
  const keys = calls.map((call) => claimsOf(call.headers.authorization.split(" ")[1], KEY).client);
  assert.match(keys[0], /^[a-f0-9]{64}$/);
  assert.equal(keys[0], keys[1]);
  assert.notEqual(keys[0], keys[2]);
  assert.ok(calls.every((call) => !JSON.stringify(call.headers).includes("192.0.2.")));
});

test("pagination and retry headers survive the Worker response", async () => {
  const env = { APP_ORIGIN: APP, ASSETS: { async fetch() { return new Response(""); } } };
  const response = await handleComments(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}&cursor=next`), env,
    async (url) => { assert.equal(new URL(url).searchParams.get("cursor"), "next"); return Response.json([], { headers: { "x-next-cursor": "later", "retry-after": "23", link: '<?cursor=later&limit=50>; rel="next"' } }); });
  assert.equal(response.headers.get("x-next-cursor"), "later");
  assert.equal(response.headers.get("retry-after"), "23");
  assert.equal(response.headers.get("link"), '<?cursor=later&limit=50>; rel="next"');
});

test("an oversized declared length is refused without reading the body", async () => {
  const { run, calls } = setup();
  let read = false;
  let cancelled = false;
  const body = new ReadableStream({ pull() { read = true; }, cancel() { cancelled = true; } }, { highWaterMark: 0 });
  const request = new Request(`${SITE}/api/blog-comments`, { method: "POST", headers: { "content-length": "65537" }, body, duplex: "half" });
  assert.equal((await run(request)).status, 413);
  assert.equal(read, false);
  assert.equal(cancelled, true);
  assert.deepEqual(calls, []);
});
