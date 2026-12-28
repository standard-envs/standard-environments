// Draft reviews at the Worker: a review link opens only its own draft while the API keeps it
// on, and author and reviewer calls reach the API with the cookie's token as their bearer.
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { test } from "node:test";
import { handleDrafts } from "../worker/drafts.ts";

const KEY = "worker-test-key-that-is-at-least-32-bytes";
// Minted by ge_api.services.blog_drafts.issue_token for dev-admin with this key.
const DRAFT_TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJkZXYtYWRtaW4iLCJhdWQiOiJnZS1ibG9nLWRyYWZ0cyIsImlzcyI6ImdlLWFwaSIsImlhdCI6MTc5MjYwMjg3OSwiZXhwIjoxNzkyNjQ2MDc5LCJqdGkiOiIxM2VjM2NiNy1hYTMyLTRmYTgtYWMxZC0zYTM1NjNhZTlmYTAifQ.pXVgv88zQQ8Avn5v0EFlkRbTt_tcgkBeCLMG8QmRQgM";
/** The test clock: a minute after DRAFT_TOKEN was minted. */
const NOW = () => (1792602879 + 60) * 1000;
const POST = "/blog/drafts/evaluation-refinement-loops/";
const NOTE = "/blog/drafts/notes/harness-draft/";
// Minted by ge_api.services.blog_reviews.link_token (mint_without_expiry) with this key.
const LINK = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJwb3N0IjoiL2Jsb2cvZHJhZnRzL2V2YWx1YXRpb24tcmVmaW5lbWVudC1sb29wcy8iLCJzdWIiOiIzZjJiOWMxZS02YTdkLTRlMWYtOWIyYS0xYzNkNWU3ZjlhMGIiLCJhdWQiOiJnZS1ibG9nLXJldmlldyIsImlzcyI6ImdlLWFwaSIsImlhdCI6MTc5Mjk3Mjg2MSwianRpIjoiOTk4NWQzYTgtMDU1ZS00MjdhLWJhYWUtZDg2MjZhODVhNWE4In0.ZSzBhkF9MfSswEj7z4R0ule1R8PxP3vJn4B1WdnFrq0";
const NOTE_LINK = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJwb3N0IjoiL2Jsb2cvZHJhZnRzL25vdGVzL2hhcm5lc3MtZHJhZnQvIiwic3ViIjoiOGQ0ZTJhNmMtMWIzZi00YTVkLThlN2MtOWYwYTFiMmMzZDRlIiwiYXVkIjoiZ2UtYmxvZy1yZXZpZXciLCJpc3MiOiJnZS1hcGkiLCJpYXQiOjE3OTI5NzI4NjEsImp0aSI6ImFlYmQ3MDMyLTQ5ZTYtNGZmNC1iYjgxLWNlMGVmNDMxZjQ2MiJ9.r3Ywj6ux7nWPv0WsZuXDsx1k0QqNAQ5v6DKPWCLEGyw";
const SITE = "https://standardenvs.com";
const APP = "https://dev.standardenvs.com";

/** An env whose built pages are `pages`, and an API stub answering `status` and recording calls. */
function setup({ pages = [POST, NOTE, "/blog/drafts/"], status = 200, down = false } = {}) {
  const served = [];
  const calls = [];
  const env = {
    BLOG_DRAFT_SECRET: KEY,
    APP_ORIGIN: APP,
    ASSETS: {
      /** Answers a stand-in page for a built path and the 404 page for anything else. */
      async fetch(request) {
        const path = new URL(request.url).pathname;
        served.push(path);
        return pages.includes(path) ? new Response("page", { headers: { "content-type": "text/html" } }) : new Response("missing", { status: 404 });
      },
    },
  };
  /** Records the call and answers `status`, or throws when the API is down. */
  const api = async (url, init) => {
    calls.push({ url: String(url), method: init.method, headers: init.headers, body: init.body ? await new Response(init.body).text() : undefined });
    if (down) throw new TypeError("fetch failed");
    return Response.json({ ok: true }, { status });
  };
  /** Runs the Worker's draft gate on `request` against this env, clock and stub. */
  const run = (request) => handleDrafts(request, env, NOW, api);
  return { env, api, served, calls, run };
}

/** A request to `path` on the public site carrying `cookies`, from the site's own pages unless `site` says otherwise. */
const at = (path, { cookies = [], method = "GET", body, headers = {}, site = "same-origin" } = {}) =>
  new Request(`${SITE}${path}`, { method, body, headers: {
    ...(site ? { "sec-fetch-site": site } : {}), ...headers, ...(cookies.length ? { cookie: cookies.join("; ") } : {}),
  } });
/** The review cookie the handoff sets for a link `token`. */
const reviewer = (token = LINK) => `ge_review=${token}`;
const author = `ge_drafts=${DRAFT_TOKEN}`;

test("the review link page moves the token from the fragment into a POST, uncached", async () => {
  const { run } = setup();
  const response = await run(at("/blog/drafts/_review"));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("referrer-policy"), "same-origin");
  assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.match(await response.text(), /location\.hash/);
});

test("a valid link sets a cookie scoped to the draft the token names, whatever the URL says", async () => {
  const { run, calls } = setup();
  const response = await run(at("/blog/drafts/_review?post=/blog/drafts/other/", { method: "POST", body: new URLSearchParams({ t: LINK }) }));
  assert.equal(response.status, 303);
  assert.equal(response.headers.get("location"), POST);
  assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow");
  const cookie = response.headers.get("set-cookie");
  assert.match(cookie, new RegExp(`^ge_review=${LINK}; Path=${POST}; Max-Age=\\d+; HttpOnly; Secure; SameSite=Lax$`));
  assert.deepEqual(calls.map((c) => c.url), [`${APP}/api/blog/review/session`]);
  assert.equal(calls[0].headers.authorization, `Bearer ${LINK}`);
});

test("a link signed with another key, or a draft token, is refused without asking the API", async () => {
  const { run, calls } = setup();
  for (const token of [LINK.slice(0, -2) + "xx", DRAFT_TOKEN]) {
    const response = await run(at("/blog/drafts/_review", { method: "POST", body: new URLSearchParams({ t: token }) }));
    assert.equal(response.status, 403);
    assert.equal(response.headers.get("set-cookie"), null);
  }
  assert.deepEqual(calls, []);
});

test("a revoked link says it is off, and an unreachable API is a 503", async () => {
  const off = await setup({ status: 401 }).run(at("/blog/drafts/_review", { method: "POST", body: new URLSearchParams({ t: LINK }) }));
  assert.equal(off.status, 403);
  assert.match(await off.text(), /turned off this review link/);
  const down = await setup({ down: true }).run(at("/blog/drafts/_review", { method: "POST", body: new URLSearchParams({ t: LINK }) }));
  assert.equal(down.status, 503);
});

test("a reviewer's cookie opens their draft, privately, after the API confirms the link", async () => {
  const { run, served, calls } = setup();
  const response = await run(at(POST, { cookies: [reviewer()] }));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "private, no-store");
  assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.deepEqual(served, [POST]);
  assert.equal(calls[0].headers.authorization, `Bearer ${LINK}`);
});

test("a reviewer's cookie never opens the drafts list or another draft", async () => {
  for (const path of ["/blog/drafts/", NOTE]) {
    const { run, served, calls } = setup();
    const response = await run(at(path, { cookies: [reviewer()] }));
    assert.equal(response.status, 302);
    assert.match(response.headers.get("location"), /\/blog\/draft-access\?return=/);
    assert.deepEqual(served, []);
    assert.deepEqual(calls, []);
  }
});

test("each of two review cookies in one browser opens only its own draft", async () => {
  const { run } = setup();
  const both = [reviewer(), reviewer(NOTE_LINK)];
  assert.equal((await run(at(POST, { cookies: both }))).status, 200);
  assert.equal((await run(at(NOTE, { cookies: both }))).status, 200);
});

test("a revoked reviewer sees the off notice, with a way back for an author", async () => {
  const alone = await setup({ status: 401 }).run(at(POST, { cookies: [reviewer()] }));
  assert.equal(alone.status, 403);
  assert.doesNotMatch(await alone.text(), /Switch to author view/);
  const withAuthor = await setup({ status: 401 }).run(at(POST, { cookies: [reviewer(), author] }));
  assert.match(await withAuthor.text(), new RegExp(`href="${POST}_review/leave">Switch to author view`));
});

test("a published draft sends its reviewer to the public post, and takes no more comments", async () => {
  const { run, calls } = setup({ pages: ["/blog/evaluation-refinement-loops/"] });
  const page = await run(at(POST, { cookies: [reviewer()] }));
  assert.equal(page.status, 410);
  assert.equal(page.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.match(await page.text(), /This draft has been published\. <a href="\/blog\/evaluation-refinement-loops\/">Read the post<\/a>/);
  const save = await run(at(`${POST}_review/comments`, { cookies: [reviewer()], method: "POST", body: "{}", headers: { "content-type": "application/json" } }));
  assert.equal(save.status, 410);
  assert.equal(save.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.deepEqual(calls, []);
  const gone = await setup({ pages: [] }).run(at(POST, { cookies: [reviewer()] }));
  assert.equal(gone.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.match(await gone.text(), /no longer available/);
});

test("the mode call says reviewer when both cookies are held, else author, else 401", async () => {
  const { run } = setup();
  assert.deepEqual(await (await run(at(`${POST}_review/mode`, { cookies: [reviewer(), author] }))).json(), { mode: "reviewer", alsoAuthor: true });
  assert.deepEqual(await (await run(at(`${POST}_review/mode`, { cookies: [author] }))).json(), { mode: "author", alsoAuthor: true });
  assert.equal((await run(at(`${POST}_review/mode`))).status, 401);
});

test("leaving the reviewer view clears only that draft's review cookie", async () => {
  const response = await setup().run(at(`${POST}_review/leave`, { cookies: [reviewer(), author] }));
  assert.equal(response.status, 303);
  assert.equal(response.headers.get("location"), POST);
  assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.equal(response.headers.get("set-cookie"), `ge_review=; Path=${POST}; Max-Age=0; HttpOnly; Secure; SameSite=Lax`);
});

test("a reviewer's comment goes to the API with the token as its bearer, never as a cookie", async () => {
  const { run, calls } = setup();
  const body = JSON.stringify({ block_id: "p-0c4d2e9a51", body: "Clearer?" });
  const response = await run(at(`${POST}_review/comments`, { cookies: [reviewer(), author], method: "POST", body, headers: { "content-type": "application/json" } }));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.deepEqual(calls.map((c) => [c.method, c.url]), [["POST", `${APP}/api/blog/review/comments`]]);
  assert.equal(calls[0].headers.authorization, `Bearer ${LINK}`);
  assert.equal(calls[0].headers.cookie, undefined);
  assert.equal(calls[0].body, body);
});

test("a reviewer call without a link cookie for that draft is refused", async () => {
  const { run, calls } = setup();
  assert.equal((await run(at(`${POST}_review/comments`, { cookies: [author] }))).status, 401);
  assert.equal((await run(at(`${POST}_review/comments`, { cookies: [reviewer(NOTE_LINK)] }))).status, 401);
  assert.deepEqual(calls, []);
});

test("an author call carries the draft cookie's token, keeps its query, and needs that cookie", async () => {
  const { run, calls } = setup();
  const response = await run(at("/blog/drafts/_api/reviews?post_path=%2Fblog%2Fdrafts%2Fx%2F", { cookies: [author] }));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.deepEqual(calls.map((c) => c.url), [`${APP}/api/blog/reviews?post_path=%2Fblog%2Fdrafts%2Fx%2F`]);
  assert.equal(calls[0].headers.authorization, `Bearer ${DRAFT_TOKEN}`);
  const missing = await run(at("/blog/drafts/_api/reviews/posts", { cookies: [reviewer()] }));
  assert.equal(missing.status, 401);
  assert.equal(missing.headers.get("x-robots-tag"), "noindex, nofollow");
  const notFound = await run(at("/blog/drafts/_api/draft-access", { cookies: [author] }));
  assert.equal(notFound.status, 404);
  assert.equal(notFound.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.equal(calls.length, 1);
});

test("an unreachable API answers an author call with a 503", async () => {
  const response = await setup({ down: true }).run(at("/blog/drafts/_api/reviews/posts", { cookies: [author] }));
  assert.equal(response.status, 503);
});

test("an author with no review cookie still gets the draft as before", async () => {
  const { run, calls } = setup();
  const response = await run(at(POST, { cookies: [author] }));
  assert.equal(response.status, 200);
  assert.deepEqual(calls, []);
});

test("a write from another site is refused at the handoff and both forwarders, setting and calling nothing", async () => {
  const json = { "content-type": "application/json" };
  for (const site of ["cross-site", "same-site", "none"]) {
    const { run, calls } = setup();
    const handoff = await run(at("/blog/drafts/_review", { method: "POST", body: new URLSearchParams({ t: LINK }), site }));
    assert.equal(handoff.status, 403, site);
    assert.equal(handoff.headers.get("set-cookie"), null);
    const save = await run(at(`${POST}_review/comments`, { cookies: [reviewer()], method: "POST", body: "{}", headers: json, site }));
    assert.equal(save.status, 403, site);
    const round = await run(at("/blog/drafts/_api/reviews/rounds", { cookies: [author], method: "POST", body: "{}", headers: json, site }));
    assert.equal(round.status, 403, site);
    const remove = await run(at("/blog/drafts/_api/comments/9b1f", { cookies: [author], method: "DELETE", site }));
    assert.equal(remove.status, 403, site);
    assert.deepEqual(calls, []);
  }
});

test("without Sec-Fetch-Site, a write passes only when its Origin is this site", async () => {
  /** An author's round POST with no Sec-Fetch-Site, sent from `origin` when given. */
  const send = (origin) => at("/blog/drafts/_api/reviews/rounds", {
    cookies: [author], method: "POST", body: "{}", site: null, headers: { "content-type": "application/json", ...(origin ? { origin } : {}) },
  });
  const { run, calls } = setup();
  for (const origin of [undefined, "null", APP, "https://evil.example"]) assert.equal((await run(send(origin))).status, 403, String(origin));
  assert.deepEqual(calls, []);
  assert.equal((await run(send(SITE))).status, 200);
  assert.equal(calls.length, 1);
});

test("reads are untouched by the site check", async () => {
  const { run, calls } = setup();
  assert.equal((await run(at("/blog/drafts/_review", { site: "cross-site" }))).status, 200);
  assert.equal((await run(at(`${POST}_review/comments`, { cookies: [reviewer()], site: "cross-site" }))).status, 200);
  assert.equal((await run(at("/blog/drafts/_api/reviews/posts", { cookies: [author], site: "cross-site" }))).status, 200);
  assert.deepEqual(calls.map((c) => c.method), ["GET", "GET"]);
});

// Minted by ge_api.services.blog_reviews.link_token (mint_without_expiry) with this key, for a draft slug that is not ASCII.
const CAFE_LINK = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJwb3N0IjoiL2Jsb2cvZHJhZnRzL2NhZlx1MDBlOS8iLCJzdWIiOiI1YzFlN2EyYi0zZDRmLTRlNmEtOGI5Yy0wZDFlMmYzYTRiNWMiLCJhdWQiOiJnZS1ibG9nLXJldmlldyIsImlzcyI6ImdlLWFwaSIsImlhdCI6MTc5MzAwMDY0MywianRpIjoiN2VhYWExYmYtZTJiNS00OTM2LTk0NzQtZmY2NDRjZGJjMjkwIn0.9lI3jEbZQVz6jvstnuExMrGkr_xQbIVdMZyeUQc6bBs";

test("a link to a draft whose slug is not ASCII opens it under the path a request spells", async () => {
  // A request's pathname percent-encodes the slug, while the token names it as written.
  const cafe = new URL("/blog/drafts/café/", SITE).pathname;
  const { run } = setup({ pages: [cafe] });
  const handoff = await run(at("/blog/drafts/_review", { method: "POST", body: new URLSearchParams({ t: CAFE_LINK }) }));
  assert.equal(handoff.status, 303);
  assert.equal(handoff.headers.get("location"), cafe);
  assert.match(handoff.headers.get("set-cookie"), new RegExp(`; Path=${cafe};`));
  const page = await run(at(cafe, { cookies: [reviewer(CAFE_LINK)] }));
  assert.equal(page.status, 200);
  assert.equal(await page.text(), "page");
});

test("when the API is down, an author holding a review cookie still gets a way back to author view", async () => {
  const alone = await setup({ down: true }).run(at(POST, { cookies: [reviewer()] }));
  assert.equal(alone.status, 503);
  assert.equal(alone.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.doesNotMatch(await alone.text(), /Switch to author view/);
  const withAuthor = await setup({ down: true }).run(at(POST, { cookies: [reviewer(), author] }));
  assert.equal(withAuthor.status, 503);
  assert.equal(withAuthor.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.match(await withAuthor.text(), new RegExp(`href="${POST}_review/leave">Switch to author view`));
});

// Kept versions. A draft page as Post.astro writes it carries its build commit (git rev-parse HEAD).
const BUILD = "066be821f6104a1cdc06f6858cfa5d951143b54e";
const LIVE_BUILD = "5d6791225a1c3e9f0b7d4c2a8e6f1b3d5c7a9e0f";
// The build's file list, as astro.config.mjs's review-assets step writes it: every /_astro/ file, images included.
const ASSET_NAMES = ["_astro/a.png", "_astro/b.png", "_astro/blog.BqL3x9Zk.css", "_astro/review-page.D8kT2mQa.js"];
/** A draft page built at `commit`, its /_astro/ references in src, href and srcset as Astro writes them. */
const pageFor = (commit) => `<!doctype html><meta name="ge-build-commit" content="${commit}"><link rel="stylesheet" href="/_astro/blog.BqL3x9Zk.css">`
  + `<h1>Built at ${commit}</h1><img src="/_astro/a.png" srcset="/_astro/a.png 1x, /_astro/b.png 2x"><p>Astro writes /_astro/ files.</p>`;
const VERSION_ID = "4b8e2f1a-9c3d-4e5f-a6b7-c8d9e0f1a2b3";

/** A stand-in for the app's version and file routes, answering as services/api/src/ge_api/routers/blog_reviews.py does. */
function app({ files = {}, pinned = null, failPage = false } = {}) {
  const versions = new Map();
  const stored = new Map(Object.entries(files).map(([name, body]) => [name, { body, type: "text/plain" }]));
  const calls = [];
  /** Records the call and answers it like the API, through the app's blog bridge. */
  const api = async (url, init = {}) => {
    const { pathname, searchParams } = new URL(url);
    const path = pathname.slice("/api/blog/".length);
    const body = init.body === undefined ? undefined : await new Response(init.body).text();
    const headers = new Headers(init.headers);
    calls.push({ method: init.method ?? "GET", path, body, bearer: headers.get("authorization"), type: headers.get("content-type") });
    const key = `${searchParams.get("post_path")}|${searchParams.get("build_commit")}`;
    if (path === "reviews/versions") {
      if (init.method === "POST") versions.set(key, { id: VERSION_ID, number: versions.size + 1, build_commit: searchParams.get("build_commit"), created_at: "2026-10-26T18:00:00Z", html: body });
      const version = versions.get(key);
      return version ? Response.json(version) : Response.json({ detail: "no version of this post from that build" }, { status: 404 });
    }
    if (path === "reviews/missing-files") return Response.json({ missing: JSON.parse(body).names.filter((n) => !stored.has(n)) });
    if (path.startsWith("reviews/files/")) {
      stored.set(path.slice("reviews/files/".length), { body, type: headers.get("content-type") });
      return new Response(null, { status: 204 });
    }
    if (path === "review/session") return Response.json({ email: "ada@example.com", name: null, can_comment: true, version: pinned });
    if (path === "review/page") {
      if (failPage) return Response.json({ detail: "boom" }, { status: 500 });
      return pinned === null ? Response.json({ detail: "this link reads the live draft" }, { status: 404 }) : new Response(pageFor(BUILD), { headers: { "content-type": "text/html; charset=utf-8" } });
    }
    if (path.startsWith("review/files/")) {
      const file = stored.get(path.slice("review/files/".length));
      return file ? new Response(file.body, { headers: { "content-type": file.type } }) : Response.json({ detail: "no such file" }, { status: 404 });
    }
    return Response.json({});
  };
  return { api, calls, versions, stored };
}

/** An env whose live draft is built at `commit` with `list` as its file list, against the app stand-in `backend`. */
function buildSetup({ commit = BUILD, list = ASSET_NAMES, backend = app() } = {}) {
  const assets = { [POST]: pageFor(commit), "/blog/drafts/_review-assets.json": JSON.stringify(list), ...Object.fromEntries(ASSET_NAMES.map((n) => [`/${n}`, `contents of ${n}`])) };
  const env = {
    BLOG_DRAFT_SECRET: KEY, APP_ORIGIN: APP,
    ASSETS: {
      /** Answers this build's files, and the 404 page for anything else. */
      async fetch(request) {
        const path = new URL(request.url).pathname;
        const type = path.endsWith(".css") ? "text/css" : path.endsWith(".png") ? "image/png" : "text/html";
        return path in assets ? new Response(assets[path], { headers: { "content-type": type } }) : new Response("missing", { status: 404 });
      },
    },
  };
  return { env, ...backend, run: (request) => handleDrafts(request, env, NOW, backend.api) };
}

/** An author's share call to `path` with a JSON `body`, from the site's own pages. */
const share = (path, body) => at(path, { cookies: [author], method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json" } });
const MEMBERS = "/blog/drafts/_api/reviews/rounds/7d1f0c2e-5b8a-4c3d-9e6f-1a2b3c4d5e6f/members";

test("starting a round keeps the live build as a version once, page last, and tells the API which", async () => {
  const { run, calls, versions, stored } = buildSetup();
  const round = await run(share("/blog/drafts/_api/reviews/rounds", { post_path: POST, build_commit: BUILD, blocks: [] }));
  assert.equal(round.status, 200);
  assert.deepEqual(calls.map((c) => `${c.method} ${c.path}`), [
    "GET reviews/versions", "POST reviews/missing-files",
    "POST reviews/files/a.png", "POST reviews/files/b.png",
    "POST reviews/files/blog.BqL3x9Zk.css", "POST reviews/files/review-page.D8kT2mQa.js",
    "POST reviews/versions", "POST reviews/rounds",
  ]);
  assert.ok(calls.every((c) => c.bearer === `Bearer ${DRAFT_TOKEN}`), "every call carries the author's token");
  assert.equal(JSON.parse(calls.at(-1).body).version_id, VERSION_ID);
  assert.equal(stored.get("blog.BqL3x9Zk.css").type, "text/css");
  assert.equal(stored.get("a.png").type, "image/png", "the page's images are stored with it");
  const image = await run(at(`${POST}_review/files/a.png`, { cookies: [reviewer()] }));
  assert.equal(image.status, 200);
  assert.equal(await image.text(), "contents of _astro/a.png");
  const page = versions.get(`${POST}|${BUILD}`).html;
  assert.match(page, new RegExp(`href="${POST}_review/files/blog\\.BqL3x9Zk\\.css"`));
  assert.match(page, new RegExp(`src="${POST}_review/files/a\\.png" srcset="${POST}_review/files/a\\.png 1x, ${POST}_review/files/b\\.png 2x"`));
  assert.match(page, /<p>Astro writes \/_astro\/ files\.<\/p>/, "text outside attributes is left alone");
  calls.length = 0;
  const added = await run(share(MEMBERS, { email: "late@example.com", post_path: POST }));
  assert.equal(added.status, 200);
  assert.deepEqual(calls.map((c) => `${c.method} ${c.path}`), ["GET reviews/versions", `POST ${MEMBERS.slice("/blog/drafts/_api/".length)}`], "the same build is kept once");
  assert.equal(JSON.parse(calls.at(-1).body).version_id, VERSION_ID);
});

test("files the app already stores are not sent again", async () => {
  const { run, calls } = buildSetup({ backend: app({ files: { "blog.BqL3x9Zk.css": "from an earlier build" } }) });
  await run(share("/blog/drafts/_api/reviews/rounds", { post_path: POST, build_commit: BUILD, blocks: [] }));
  assert.deepEqual(calls.filter((c) => c.path.startsWith("reviews/files/")).map((c) => c.path), ["reviews/files/a.png", "reviews/files/b.png", "reviews/files/review-page.D8kT2mQa.js"]);
});

test("a share whose build cannot be kept answers 503, storing no version and starting no round", async () => {
  const { run, calls, versions } = buildSetup({ list: [...ASSET_NAMES, "_astro/gone.js"] });
  const response = await run(share("/blog/drafts/_api/reviews/rounds", { post_path: POST, build_commit: BUILD, blocks: [] }));
  assert.equal(response.status, 503);
  assert.match((await response.json()).detail, /could not be kept/);
  assert.equal(versions.size, 0, "no page means no half version is served");
  assert.ok(!calls.some((c) => c.path === "reviews/rounds"));
});

test("a build made outside a checkout is shared live, with no version", async () => {
  const { run, calls } = buildSetup({ commit: "unknown" });
  await run(share(MEMBERS, { email: "late@example.com", post_path: POST }));
  assert.equal(calls.length, 1);
  assert.equal(JSON.parse(calls[0].body).version_id, undefined);
});

test("a reviewer reads the version kept for them, and a reviewer with none reads live", async () => {
  const frozen = await buildSetup({ commit: LIVE_BUILD, backend: app({ pinned: 1 }) }).run(at(POST, { cookies: [reviewer()] }));
  assert.equal(frozen.status, 200);
  assert.equal(frozen.headers.get("cache-control"), "private, no-store");
  assert.equal(frozen.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.match(await frozen.text(), new RegExp(`Built at ${BUILD}`));
  const live = await buildSetup({ commit: LIVE_BUILD }).run(at(POST, { cookies: [reviewer()] }));
  assert.equal(live.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.match(await live.text(), new RegExp(`Built at ${LIVE_BUILD}`));
});

test("a reviewer whose version the app cannot give gets a 503, never the live draft", async () => {
  const response = await buildSetup({ commit: LIVE_BUILD, backend: app({ pinned: 1, failPage: true }) }).run(at(POST, { cookies: [reviewer()] }));
  assert.equal(response.status, 503);
  assert.doesNotMatch(await response.text(), new RegExp(LIVE_BUILD));
});

test("publishing still closes a reviewer's kept version", async () => {
  const { env, api } = buildSetup({ backend: app({ pinned: 1 }) });
  env.ASSETS = { fetch: async () => new Response("missing", { status: 404 }) };
  assert.equal((await handleDrafts(at(POST, { cookies: [reviewer()] }), env, NOW, api)).status, 410);
});

test("a kept file is served under its draft with the reviewer's token, and needs that token", async () => {
  const { run, calls } = buildSetup({ backend: app({ files: { "review-page.D8kT2mQa.js": "old chunk", "_slug_.astro_astro_type_script_index_0_lang.BxtkkQxi.js": "route chunk" } }) });
  const file = await run(at(`${POST}_review/files/review-page.D8kT2mQa.js`, { cookies: [reviewer()] }));
  assert.equal(file.status, 200);
  assert.equal(await file.text(), "old chunk");
  assert.equal(file.headers.get("cache-control"), "private, max-age=31536000, immutable");
  assert.equal(file.headers.get("x-robots-tag"), "noindex, nofollow");
  assert.deepEqual(calls.map((c) => [c.path, c.bearer]), [["review/files/review-page.D8kT2mQa.js", `Bearer ${LINK}`]]);
  assert.equal((await run(at(`${POST}_review/files/never-kept.js`, { cookies: [reviewer()] }))).status, 404);
  const routed = "_slug_.astro_astro_type_script_index_0_lang.BxtkkQxi.js";
  const chunk = await run(at(`${POST}_review/files/${routed}`, { cookies: [reviewer()] }));
  assert.equal(chunk.status, 200, "a bracketed route's chunk starts with an underscore");
  assert.equal(await chunk.text(), "route chunk");
  calls.length = 0;
  assert.equal((await run(at(`${POST}_review/files/review-page.D8kT2mQa.js`))).status, 401);
  assert.deepEqual(calls, [], "no token, no API call");
});

test("a share whose body is not JSON reaches the API as sent, for it to refuse", async () => {
  const { run, calls } = buildSetup();
  await run(at("/blog/drafts/_api/reviews/rounds", { cookies: [author], method: "POST", body: "{not json", headers: { "content-type": "application/json" } }));
  assert.deepEqual(calls.map((c) => c.body), ["{not json"]);
});
