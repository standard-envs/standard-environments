// Public comments at the Worker: reads pass straight to the app; a post is passed on only for a
// published post page this build has, and never carries a credential.
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { test } from "node:test";
import { handleComments } from "../worker/comments.ts";

const SITE = "https://general-environments.ai";
const APP = "https://dev.general-environments.ai";
// A published post's href as src/lib/posts.ts toPost writes it.
const POST = "/blog/evaluation-refinement-loops/";

/** An env with the given built pages, and an API stub that records calls. */
function setup(pages = [POST, "/blog/drafts/x/"]) {
  const calls = [];
  const env = {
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
  return { calls, run: (request) => handleComments(request, env, api) };
}

const posting = (body, headers = {}) => new Request(`${SITE}/api/blog-comments`, { method: "POST", headers: { "content-type": "application/json", ...headers }, body });

test("a read goes to the app's bridge with its query and no credential", async () => {
  const { run, calls } = setup();
  const response = await run(new Request(`${SITE}/api/blog-comments?post=${encodeURIComponent(POST)}`, { headers: { cookie: "ge_drafts=x" } }));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.deepEqual(calls.map((c) => [c.method, c.url]), [["GET", `${APP}/api/blog/comments?post=${encodeURIComponent(POST)}`]]);
  assert.equal(calls[0].headers.authorization, undefined);
  assert.equal(calls[0].headers.cookie, undefined);
});

test("a comment on a built, published post is passed on unchanged", async () => {
  const { run, calls } = setup();
  const body = JSON.stringify({ post: POST, name: "Ada", body: "Nice." });
  assert.equal((await run(posting(body, { authorization: "Bearer stolen" }))).status, 200);
  assert.equal(calls[0].url, `${APP}/api/blog/comments`);
  assert.equal(calls[0].body, body);
  assert.equal(calls[0].headers.authorization, undefined);
});

test("a comment on a draft, a missing page or unreadable JSON is refused before the app", async () => {
  const { run, calls } = setup();
  for (const post of ["/blog/drafts/x/", "/blog/never-built/", "/contact/"]) {
    assert.equal((await run(posting(JSON.stringify({ post, body: "Hi" })))).status, 404, post);
  }
  assert.equal((await run(posting("{not json"))).status, 400);
  assert.equal((await run(new Request(`${SITE}/api/blog-comments`, { method: "DELETE" }))).status, 405);
  assert.deepEqual(calls, []);
});
