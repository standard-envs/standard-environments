// Public comments at the Worker: a read or a post is passed on only for a published post page this
// build has, and a post is signed by the Worker for that post and nothing else.
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { test } from "node:test";
import { handleComments } from "../worker/comments.ts";

const KEY = "worker-test-key-that-is-at-least-32-bytes";
const SITE = "https://standardenvs.com";
const APP = "https://dev.standardenvs.com";
// A published post's href as src/lib/posts.ts toPost writes it.
const POST = "/blog/evaluation-refinement-loops/";

/** An env with the given built pages, and an API stub that records calls. */
function setup(pages = [POST, "/blog/drafts/x/"], secret = KEY) {
  const calls = [];
  const assetPaths = [];
  const env = {
    BLOG_DRAFT_SECRET: secret,
    APP_ORIGIN: APP,
    ASSETS: {
      /** Records each page lookup and answers whether the path was built. */
      async fetch(request) {
        const path = new URL(request.url).pathname;
        assetPaths.push(path);
        return new Response("", { status: pages.includes(path) ? 200 : 404 });
      },
    },
  };
  /** Records the call and answers with an empty list. */
  const api = async (url, init) => {
    calls.push({ url: String(url), method: init.method, headers: init.headers, body: init.body ? await new Response(init.body).text() : undefined });
    return Response.json([]);
  };
  /** Runs the Worker's comment handler on `request` against this env and stub. */
  const run = (request) => handleComments(request, env, api);
  return { calls, assetPaths, run };
}

/** A comment POST to the Worker carrying `body` and any extra `headers`. */
const posting = (body, headers = {}) => new Request(`${SITE}/api/blog-comments`, { method: "POST", headers: { "content-type": "application/json", "cf-connecting-ip": "192.0.2.1", origin: SITE, ...headers }, body });

test("a read goes to the app's bridge with its query and no credential", async () => {
  const { run, calls } = setup();
  const response = await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}`, { headers: { cookie: "ge_drafts=x" } }));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.deepEqual(calls.map((c) => [c.method, c.url]), [["GET", `${APP}/api/blog/comments?post=${encodeURIComponent(POST)}`]]);
  assert.equal(calls[0].headers.authorization, undefined);
  assert.equal(calls[0].headers.cookie, undefined);
});

/** The checked post must be the only post the API can receive. */
test("a read with duplicate posts is refused without contacting the API", /** Do not forward an ambiguous post. */ async () => {
  const { run, calls } = setup();
  const response = await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}&post=${encodeURIComponent("/blog/unpublished/")}`));
  assert.equal(response.status, 404);
  assert.deepEqual(calls, []);
});

test("a read without a post is refused without contacting the API", /** Do not forward an unchecked post. */ async () => {
  const { run, calls } = setup();
  const response = await run(new Request(`${SITE}/api/blog-comments`));
  assert.equal(response.status, 404);
  assert.deepEqual(calls, []);
});

/** Refuses browser writes that could spend another visitor's IP quota. */
test("a cross-site no-cors text/plain JSON post is refused before reading or forwarding", async () => {
  const { run, calls } = setup();
  const request = new Request(`${SITE}/api/blog-comments`, {
    method: "POST", mode: "no-cors", headers: {
      "content-type": "text/plain;charset=UTF-8", "sec-fetch-site": "cross-site", origin: "https://attacker.example", "cf-connecting-ip": "192.0.2.1",
    }, body: JSON.stringify({ post: POST, name: "Forged", body: "Consumes a visitor's quota." }),
  });
  const response = await run(request);
  assert.equal(response.status, 403);
  assert.deepEqual(await response.json(), { detail: "This request came from another site, so it was not accepted." });
  assert.equal(request.bodyUsed, false);
  assert.deepEqual(calls, []);
});

/** Applies the shared fetch-metadata policy, including its Origin fallback for nonbrowser callers. */
test("comment posts use the site's write-origin policy and reads remain public", async () => {
  for (const [headers, status] of [
    [{ "sec-fetch-site": "same-origin" }, 200],
    [{ "sec-fetch-site": "same-origin", origin: "" }, 200],
    [{ "sec-fetch-site": "same-origin", origin: APP }, 200],
    [{ "sec-fetch-site": "cross-site" }, 403],
    [{ "sec-fetch-site": "same-site", origin: APP }, 403],
    [{ "sec-fetch-site": "same-site" }, 403],
    [{ "sec-fetch-site": "none" }, 403],
    [{ "sec-fetch-site": "" }, 403],
    [{}, 200],
    [{ origin: APP }, 403],
    [{ origin: "https://attacker.example" }, 403],
    [{ origin: "null" }, 403],
    [{ origin: "" }, 403],
  ]) {
    const { run, calls } = setup();
    const request = posting(JSON.stringify({ post: POST, body: "Hello" }), headers);
    const response = await run(request);
    assert.equal(response.status, status, JSON.stringify(headers));
    assert.equal(calls.length, status === 200 ? 1 : 0);
    assert.equal(request.bodyUsed, status === 200);
  }
  const { run, calls } = setup();
  const headerless = new Request(`${SITE}/api/blog-comments`, { method: "POST", body: JSON.stringify({ post: POST, body: "Hello" }) });
  assert.equal((await run(headerless)).status, 403);
  assert.equal(headerless.bodyUsed, false);
  assert.deepEqual(calls, []);
  for (const site of ["cross-site", "same-site"]) {
    assert.equal((await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}`, { headers: { "sec-fetch-site": site, origin: APP } }))).status, 200);
  }
  assert.deepEqual(calls.map((call) => call.method), ["GET", "GET"]);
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
  assert.equal(claims.aud, "ge-blog-comment-v2");
  assert.equal(claims.post, POST);
  assert.equal(claims.exp - claims.iat, 60);
});

test("a comment on a post with a non-ASCII slug is passed on, signed for the slug as written", async () => {
  const post = "/blog/café/";
  const { run, calls } = setup([new URL(post, SITE).pathname]);
  assert.equal((await run(posting(JSON.stringify({ post, body: "Hi" })))).status, 200);
  assert.equal(claimsOf(calls[0].headers.authorization.split(" ")[1], KEY).post, post);
});

/** Built notes may use slugs reserved for root blog routes. */
test("notes with reserved root slugs accept reads and signed comments", async () => {
  for (const post of ["/blog/notes/notes/", "/blog/notes/drafts/", "/blog/notes/topics/"]) {
    const { run, calls } = setup([post]);
    assert.equal((await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(post)}`))).status, 200, post);
    assert.equal((await run(posting(JSON.stringify({ post, body: "Hi" })))).status, 200, post);
    assert.equal(claimsOf(calls[1].headers.authorization.split(" ")[1], KEY).post, post);
  }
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

/** Enforces the 512-character published-path boundary before looking up an overlong asset. */
test("the Worker accepts a 512-character post path and rejects 513 before asset lookup", async () => {
  const valid = `/blog/${"a".repeat(505)}/`;
  const tooLong = `/blog/${"a".repeat(506)}/`;
  assert.equal(valid.length, 512);
  assert.equal(tooLong.length, 513);
  const { run, calls, assetPaths } = setup([valid]);
  const accepted = await run(posting(JSON.stringify({ post: valid, body: "At the limit" })));
  assert.equal(accepted.status, 200);
  assert.equal(claimsOf(calls[0].headers.authorization.split(" ")[1], KEY).post, valid);
  assert.deepEqual(assetPaths, [valid]);

  const rejected = await run(posting(JSON.stringify({ post: tooLong, body: "Over the limit" })));
  assert.equal(rejected.status, 404);
  assert.deepEqual(assetPaths, [valid]);
  assert.equal(calls.length, 1);
});

test("a read for a post this build does not publish is refused before the app", async () => {
  const { run, calls } = setup();
  for (const post of ["/blog/renamed-or-unpublished/", "/blog/drafts/x/", "/blog/a/../b/", ""]) {
    const response = await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(post)}`));
    assert.equal(response.status, 404, post);
  }
  assert.deepEqual(calls, []);
});

/** Confirms an oversized streamed post is cancelled before it reaches the app. */
test("oversize comment streams are cancelled before buffering the body or reaching the app", async () => {
  const { run, calls } = setup();
  let cancelled = false;
  let pulls = 0;
  const body = new ReadableStream({
    /** Supplies chunks until the Worker cancels after crossing its byte limit. */
    pull(controller) { pulls += 1; if (pulls > 3) controller.close(); else controller.enqueue(new Uint8Array(32 * 1024)); },
    /** Records cancellation of the oversized request body. */
    cancel() { cancelled = true; },
  }, { highWaterMark: 0 });
  const request = new Request(`${SITE}/api/blog-comments`, {
    method: "POST", headers: { "content-type": "application/json", "content-length": "1", "cf-connecting-ip": "192.0.2.1", origin: SITE }, body, duplex: "half",
  });
  assert.equal((await run(request)).status, 413);
  assert.equal(cancelled, true);
  assert.equal(pulls, 3);
  assert.deepEqual(calls, []);
});

/** Confirms writes require the edge-provided client address rather than a visitor header. */
test("missing Cloudflare client identity refuses writes without forwarding a spoofed identity", async () => {
  const { run, calls } = setup();
  const response = await run(posting(JSON.stringify({ post: POST, body: "Hello" }), { "cf-connecting-ip": "", "x-forwarded-for": "192.0.2.2" }));
  assert.equal(response.status, 503);
  assert.deepEqual(calls, []);
});

/** Confirms quota identities are stable, signed and do not expose client addresses. */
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

/** Confirms equivalent IPv6 spellings normalize to the same signed client key. */
test("IPv6 client quota keys are stable across equivalent address spellings", async () => {
  const { run, calls } = setup();
  const body = JSON.stringify({ post: POST, body: "Hi" });
  await run(posting(body, { "cf-connecting-ip": "2001:0db8:0000:0000:0000:0000:0000:0001" }));
  await run(posting(body, { "cf-connecting-ip": "2001:db8::1" }));
  const keys = calls.map(/** Reads the signed client claim from each forwarded request. */
    (call) => claimsOf(call.headers.authorization.split(" ")[1], KEY).client);
  assert.match(keys[0], /^[a-f0-9]{64}$/);
  assert.equal(keys[0], keys[1]);
});

/** Confirms malformed IPv6 client addresses fail closed without reaching the API. */
test("invalid IPv6 client identity refuses writes without forwarding them", async () => {
  const { run, calls } = setup();
  for (const ip of ["2001:db8::zz", "2001:db8:0:0:0:0:0:0:1"]) {
    const response = await run(posting(JSON.stringify({ post: POST, body: "Hi" }), { "cf-connecting-ip": ip }));
    assert.equal(response.status, 503, ip);
  }
  assert.deepEqual(calls, []);
});

/** Confirms a 413 page cursor and Link header survive the Worker bridge. */
test("pagination headers survive an oversized comment response from the Worker", async () => {
  const env = { APP_ORIGIN: APP, ASSETS: { /** Resolves the published post check. */ async fetch() { return new Response(""); } } };
  /** Returns the oversized-comment response after confirming the Worker forwards the cursor. */
  const api = async (url) => { assert.equal(new URL(url).searchParams.get("cursor"), "next"); return Response.json({ detail: "Stored comment exceeds the display limit." }, { status: 413, headers: { "x-next-cursor": "later", link: '<?cursor=later&limit=50>; rel="next"' } }); };
  const response = await handleComments(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}&cursor=next`), env,
    api);
  assert.equal(response.status, 413);
  assert.equal(response.headers.get("x-next-cursor"), "later");
  assert.equal(response.headers.get("link"), '<?cursor=later&limit=50>; rel="next"');
});

/** Maps an API authentication mismatch to a retryable public error and preserves other statuses. */
test("an upstream 401 becomes a retry message while other comment statuses pass through", async () => {
  const env = {
    BLOG_DRAFT_SECRET: KEY,
    APP_ORIGIN: APP,
    ASSETS: { /** Resolves the published post check. */ async fetch() { return new Response("", { status: 200 }); } },
  };
  /** Creates a valid public comment request for the Worker. */
  const post = () => posting(JSON.stringify({ post: POST, body: "Hello" }));
  /** Returns the API authentication failure that older deployments can produce. */
  const unauthorizedApi = async () => Response.json({ detail: "Unauthorized" }, { status: 401 });
  const unauthorized = await handleComments(post(), env, unauthorizedApi);
  assert.equal(unauthorized.status, 503);
  assert.deepEqual(await unauthorized.json(), { detail: "Comments are temporarily unavailable. Please try again later." });

  for (const [status, headers] of [
    [413, { "x-next-cursor": "next", link: '<?cursor=next&limit=50>; rel="next"' }],
    [429, { "retry-after": "30" }],
    [503, {}],
  ]) {
    /** Returns this status case from the API. */
    const api = async () => Response.json({ detail: "Upstream response." }, { status, headers });
    const response = await handleComments(post(), env, api);
    assert.equal(response.status, status);
    assert.deepEqual(await response.json(), { detail: "Upstream response." });
    for (const [name, value] of Object.entries(headers)) assert.equal(response.headers.get(name), value);
  }
});

/** Confirms a declared oversized post is refused without reading its stream. */
test("an oversized declared length is refused without reading the body", async () => {
  const { run, calls } = setup();
  let read = false;
  let cancelled = false;
  const body = new ReadableStream({
    /** Records any read of a body whose declared length already exceeds the cap. */
    pull() { read = true; },
    /** Records cancellation without buffering the declared oversized body. */
    cancel() { cancelled = true; },
  }, { highWaterMark: 0 });
  const request = new Request(`${SITE}/api/blog-comments`, { method: "POST", headers: { "content-length": "65537", origin: SITE }, body, duplex: "half" });
  assert.equal((await run(request)).status, 413);
  assert.equal(read, false);
  assert.equal(cancelled, true);
  assert.deepEqual(calls, []);
});
