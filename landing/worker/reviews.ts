// Draft reviews: a reviewer's link opens one draft, and both reviewers and authors reach the API
// through this Worker, which turns their HttpOnly cookie into a bearer the API verifies.

export const REVIEW_COOKIE = "ge_review";
const REVIEW_AUDIENCE = "ge-blog-review";
/** Draft pages as `toPost` (src/lib/posts.ts) builds their hrefs; `_` names are this Worker's. */
export const DRAFT_PAGE = /^\/blog\/drafts\/(?:notes\/)?[^/_][^/]*\/$/;
const REVIEWER_CALL = /^(\/blog\/drafts\/(?:notes\/)?[^/_][^/]*\/)_review\/([a-z]+)$/;
/** Long enough to outlast any review; browsers keep a cookie at most 400 days. */
const COOKIE_SECONDS = 400 * 24 * 60 * 60;
const text = new TextEncoder();

export interface ReviewEnv {
  BLOG_DRAFT_SECRET?: string;
  APP_ORIGIN?: string;
  ASSETS: { fetch(request: Request): Promise<Response> };
}

/** The build's list of its `/_astro/*` files, written by astro.config.mjs; the drafts gate keeps it private. */
const ASSET_LIST = "/blog/drafts/_review-assets.json";
/** A draft page's build commit, as Post.astro writes it; a build outside a checkout says "unknown". */
const BUILD_META = /<meta name="ge-build-commit" content="([0-9a-f]{7,40})"/;
/** A kept version's file under its draft, where the reviewer's cookie (scoped to the draft) is sent. */
const REVIEWER_FILE = /^(\/blog\/drafts\/(?:notes\/)?[^/_][^/]*\/)_review\/files\/([A-Za-z0-9_][A-Za-z0-9._-]*)$/;

/** The page with each `/_astro/` URL in its src, href and srcset pointing at its kept files under `post`;
 *  its scripts import their chunks relatively, so those follow. */
export function keptHtml(html: string, post: string): string {
  return html.replace(/(\s(?:src|href|srcset)=")([^"]*)"/g,
    (_, attr: string, value: string) => `${attr}${value.replace(/(^|[\s,])\/_astro\//g, `$1${post}_review/files/`)}"`);
}

/** Calls the app's blog API as the author holding `token`. */
function authorApi(env: ReviewEnv, api: typeof fetch, path: string, token: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("authorization", `Bearer ${token}`);
  return api(new URL(`/api/blog/${path}`, env.APP_ORIGIN), { ...init, headers, redirect: "manual" });
}

/** Keeps the live build of the draft at `post` as a numbered version in the app: on the build's first share it
 *  sends the files the app lacks, then the page, which numbers the version. Returns its id, or null to share live. */
export async function keepVersion(env: ReviewEnv, origin: string, post: string, token: string, api: typeof fetch): Promise<string | null> {
  if (!DRAFT_PAGE.test(post)) return null;
  const page = await env.ASSETS.fetch(new Request(new URL(post, origin)));
  if (!page.ok) return null;
  const html = await page.text();
  const commit = BUILD_META.exec(html)?.[1];
  if (!commit) return null;
  const query = new URLSearchParams({ post_path: post, build_commit: commit });
  // Review finding (version keyed by commit): each deploy builds its merge commit once, and a
  // rebuild of one commit differs only in its build date, so the first copy stands for it.
  const found = await authorApi(env, api, `reviews/versions?${query}`, token);
  if (found.ok) return ((await found.json()) as { id: string }).id;
  await found.body?.cancel();
  if (found.status !== 404) throw new Error(`looking up the version answered ${found.status}`);
  const listing = await env.ASSETS.fetch(new Request(new URL(ASSET_LIST, origin)));
  if (!listing.ok) throw new Error(`this build has no ${ASSET_LIST}`);
  const names = ((await listing.json()) as string[]).map((name) => name.slice("_astro/".length));
  const asked = await authorApi(env, api, "reviews/missing-files", token, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ names }),
  });
  if (!asked.ok) throw new Error(`listing stored files answered ${asked.status}`);
  for (const name of ((await asked.json()) as { missing: string[] }).missing) {
    const file = await env.ASSETS.fetch(new Request(new URL(`/_astro/${name}`, origin)));
    if (!file.ok) throw new Error(`/_astro/${name} answered ${file.status}`);
    const stored = await authorApi(env, api, `reviews/files/${name}`, token, {
      method: "POST", headers: { "content-type": file.headers.get("content-type") ?? "application/octet-stream" }, body: await file.arrayBuffer(),
    });
    await stored.body?.cancel();
    if (!stored.ok) throw new Error(`storing ${name} answered ${stored.status}`);
  }
  const kept = await authorApi(env, api, `reviews/versions?${query}`, token, {
    method: "POST", headers: { "content-type": "text/html; charset=utf-8" }, body: keptHtml(html, post),
  });
  if (!kept.ok) throw new Error(`storing the page answered ${kept.status}`);
  return ((await kept.json()) as { id: string }).id;
}

/** Decodes base64url text to bytes; throws on characters outside the alphabet. */
function fromBase64Url(value: string): Uint8Array<ArrayBuffer> {
  const binary = atob(value.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(value.length / 4) * 4, "="));
  return Uint8Array.from(binary, (c) => c.charCodeAt(0));
}

/** Encodes bytes, or text as UTF-8, as unpadded base64url. */
function toBase64Url(value: Uint8Array | string): string {
  const bytes = typeof value === "string" ? text.encode(value) : value;
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** An HS256 token carrying `claims`, signed with `secret`. */
export async function signedToken(claims: Record<string, unknown>, secret: string): Promise<string> {
  const unsigned = `${toBase64Url(JSON.stringify({ alg: "HS256", typ: "JWT" }))}.${toBase64Url(JSON.stringify(claims))}`;
  const key = await crypto.subtle.importKey("raw", text.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return `${unsigned}.${toBase64Url(new Uint8Array(await crypto.subtle.sign("HMAC", key, text.encode(unsigned))))}`;
}

/** The claims of an HS256 token this API signed with `secret`, or null. */
export async function verifiedClaims(token: string, secret: string): Promise<Record<string, unknown> | null> {
  const [head, body, signature, extra] = token.split(".");
  if (!head || !body || !signature || extra !== undefined) return null;
  try {
    if (JSON.parse(new TextDecoder().decode(fromBase64Url(head))).alg !== "HS256") return null;
    const key = await crypto.subtle.importKey("raw", text.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
    if (!(await crypto.subtle.verify("HMAC", key, fromBase64Url(signature), text.encode(`${head}.${body}`)))) return null;
    const claims = JSON.parse(new TextDecoder().decode(fromBase64Url(body)));
    return claims.iss === "ge-api" ? claims : null;
  } catch {
    return null;
  }
}

/** Whether a write came from this site's own pages; GET and HEAD always pass. `Sec-Fetch-Site`
 *  decides when the browser sends it, else the Origin must be this site's (review finding: login CSRF). */
export function fromThisSite(request: Request): boolean {
  if (request.method === "GET" || request.method === "HEAD") return true;
  const site = request.headers.get("sec-fetch-site");
  return site !== null ? site === "same-origin" : request.headers.get("origin") === new URL(request.url).origin;
}

/** What a refused cross-site write is told. */
export const CROSS_SITE = "This request came from another site, so it was not accepted.";

/** Every value of the cookie `name` on the request; a browser may send one per matching path. */
export function cookies(request: Request, name: string): string[] {
  return (request.headers.get("cookie") ?? "").split(";").flatMap((part) => {
    const [key, ...value] = part.trim().split("=");
    return key === name ? [value.join("=")] : [];
  });
}

/** The draft path a review-link token names, spelled as a request's pathname spells it, or null when it is not
 *  a valid link token. A non-ASCII slug arrives percent-encoded, so pages, cookies and redirects use that form. */
async function reviewPost(token: string, secret: string): Promise<string | null> {
  const claims = await verifiedClaims(token, secret);
  const fit = claims?.aud === REVIEW_AUDIENCE && typeof claims.sub === "string" && typeof claims.post === "string";
  if (!fit || !DRAFT_PAGE.test(claims.post as string)) return null;
  const path = new URL(claims.post as string, "https://drafts.invalid").pathname;
  return DRAFT_PAGE.test(path) ? path : null;
}

/** The request's review-link token for the draft at `post`, or "". */
export async function reviewerToken(request: Request, secret: string, post: string): Promise<string> {
  for (const token of cookies(request, REVIEW_COOKIE)) {
    if ((await reviewPost(token, secret)) === post) return token;
  }
  return "";
}

/** A small HTML notice for a reviewer, never cached or indexed; `link` adds one anchor. */
export function notice(status: number, message: string, link?: { href: string; label: string }): Response {
  /** The text with &, <, > and " as character references, safe in an attribute or element. */
  const escape = (value: string) => value.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
  const anchor = link ? ` <a href="${escape(link.href)}">${escape(link.label)}</a>` : "";
  const page = `<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex"><meta name="viewport" content="width=device-width"><title>Draft review</title><p>${escape(message)}${anchor}</p>`;
  return new Response(page, { status, headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "referrer-policy": "no-referrer" } });
}

/** A JSON answer that is never cached. */
export const json = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store", ...headers } });

/** Whether the built draft page at `post` still exists; a published draft's page is gone. */
async function draftExists(request: Request, env: ReviewEnv, post: string): Promise<boolean> {
  return (await env.ASSETS.fetch(new Request(new URL(post, request.url)))).ok;
}

/** What a reviewer sees once their draft's page is gone: a link to the public post, if any. */
async function goneNotice(request: Request, env: ReviewEnv, post: string): Promise<Response> {
  const published = post.replace(/^\/blog\/drafts\//, "/blog/");
  if ((await env.ASSETS.fetch(new Request(new URL(published, request.url)))).ok) {
    return notice(410, "This draft has been published.", { href: published, label: "Read the post" });
  }
  return notice(410, "This draft is no longer available.");
}

/** Forwards a call to the app's blog bridge with `token` as its bearer, or none. */
export async function forward(request: Request, env: ReviewEnv, apiPath: string, token: string, api: typeof fetch, body?: string): Promise<Response> {
  const target = new URL(`/api/blog/${apiPath}`, env.APP_ORIGIN);
  target.search = new URL(request.url).search;
  const headers: Record<string, string> = { accept: request.headers.get("accept") ?? "application/json" };
  if (token) headers.authorization = `Bearer ${token}`;
  const type = request.headers.get("content-type");
  if (type) headers["content-type"] = type;
  const sends = !["GET", "HEAD"].includes(request.method);
  try {
    const answer = await api(target, { method: request.method, headers, body: sends ? (body ?? request.body) : undefined, redirect: "manual" });
    const out: Record<string, string> = { "content-type": answer.headers.get("content-type") ?? "application/json", "cache-control": "no-store" };
    const disposition = answer.headers.get("content-disposition");
    if (disposition) out["content-disposition"] = disposition;
    for (const name of ["x-next-cursor", "retry-after", "link"]) {
      const value = answer.headers.get(name);
      if (value) out[name] = value;
    }
    return new Response(answer.body, { status: answer.status, headers: out });
  } catch {
    return json(503, { detail: "The review service did not answer. Try again in a minute." });
  }
}

/** The handoff page for a draft or review link: moves its token from the fragment into a POST to this
 *  same URL. `missing` shows when the fragment has none; `keepSearch` keeps the query in the address. */
export function fragmentHandoff(missing: string, keepSearch = false): Response {
  const page = `<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex"><title>Opening draft</title>
<form method="post"><input type="hidden" name="t"></form><p id="m">Opening the draft…</p>
<script>
const t = new URLSearchParams(location.hash.slice(1)).get("t");
history.replaceState(null, "", location.pathname${keepSearch ? " + location.search" : ""});
if (t) { document.forms[0].t.value = t; document.forms[0].submit(); }
else document.getElementById("m").textContent = ${JSON.stringify(missing)};
</script>`;
  // same-origin, not no-referrer: the form POST must carry this site's Origin for fromThisSite.
  return new Response(page, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "referrer-policy": "same-origin" } });
}

/** Asks the API whether a link is still on ("off" is revoked or deleted), and whether it reads a kept version. */
async function linkSession(request: Request, env: ReviewEnv, token: string, api: typeof fetch): Promise<{ state: "on" | "off" | "down"; kept: boolean }> {
  const answer = await forward(new Request(new URL(request.url).origin), env, "review/session", token, api);
  if (!answer.ok) {
    await answer.body?.cancel();
    return { state: answer.status === 401 ? "off" : "down", kept: false };
  }
  // Review finding (missing version field): versions exist only once this change's API stores
  // them, and that API always answers `version`, so a session without one has nothing pinned.
  const session = (await answer.json().catch(() => null)) as { version?: unknown } | null;
  return { state: "on", kept: typeof session?.version === "number" };
}

const OFF = "The author has turned off this review link.";
const DOWN = "The review service did not answer. Try again in a minute.";

/** `/blog/drafts/_review`: checks a link's token, then keeps it as a cookie scoped to its draft. */
export async function handleHandoff(request: Request, env: ReviewEnv, secret: string, api: typeof fetch): Promise<Response> {
  if (request.method !== "POST") return fragmentHandoff("This review link is not complete. Copy the whole link from the message and open it again.");
  if (!fromThisSite(request)) return notice(403, CROSS_SITE);
  const token = String((await request.formData().catch(() => null))?.get("t") ?? "");
  const post = await reviewPost(token, secret);
  if (post === null) return notice(403, "This review link is not valid. Copy the whole link from the message and open it again.");
  if (!(await draftExists(request, env, post))) return goneNotice(request, env, post);
  const { state } = await linkSession(request, env, token, api);
  if (state !== "on") return notice(state === "off" ? 403 : 503, state === "off" ? OFF : DOWN);
  return new Response(null, { status: 303, headers: {
    location: post, "cache-control": "no-store",
    "set-cookie": `${REVIEW_COOKIE}=${token}; Path=${post}; Max-Age=${COOKIE_SECONDS}; HttpOnly; Secure; SameSite=Lax`,
  } });
}

/** A draft page for its reviewer, as the version kept when they were added (or live, with none): served
 *  while the link is on and the draft still exists, else null. */
export async function reviewerPage(request: Request, env: ReviewEnv, secret: string, authorCookie: boolean, api: typeof fetch): Promise<Response | null> {
  const post = new URL(request.url).pathname;
  if (!DRAFT_PAGE.test(post)) return null;
  const token = await reviewerToken(request, secret, post);
  if (!token) return null;
  const asset = await env.ASSETS.fetch(request);
  if (!asset.ok) return goneNotice(request, env, post);
  const { state, kept } = await linkSession(request, env, token, api);
  // An author holding a review cookie can always leave reviewer view, which needs no API call.
  const leave = authorCookie ? { href: `${post}_review/leave`, label: "Switch to author view" } : undefined;
  if (state === "down") return notice(503, DOWN, leave);
  if (state === "off") return notice(403, OFF, leave);
  if (!kept) {
    const page = new Response(asset.body, asset);
    page.headers.set("cache-control", "private, no-store");
    return page;
  }
  await asset.body?.cancel();
  const version = await forward(new Request(new URL(request.url).origin, { headers: { accept: "text/html" } }), env, "review/page", token, api);
  if (!version.ok) {
    await version.body?.cancel();
    return notice(503, DOWN, leave);
  }
  return new Response(version.body, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "private, no-store" } });
}

/** `/blog/drafts/<post>/_review/files/<name>`: a file of the reviewer's kept version, by its hashed name. */
async function reviewerFile(request: Request, env: ReviewEnv, secret: string, api: typeof fetch, post: string, name: string): Promise<Response> {
  const token = await reviewerToken(request, secret, post);
  if (!token) return json(401, { detail: "Open the draft from your link." });
  const answer = await forward(new Request(new URL(request.url).origin), env, `review/files/${name}`, token, api);
  const file = new Response(answer.body, answer);
  if (answer.ok) file.headers.set("cache-control", "private, max-age=31536000, immutable");
  return file;
}

/** `/blog/drafts/<post>/_review/<call>`: the page's mode, leaving reviewer view, kept files and the API calls. */
export async function handleReviewerCall(request: Request, env: ReviewEnv, secret: string, authorCookie: boolean, api: typeof fetch): Promise<Response | null> {
  const file = REVIEWER_FILE.exec(new URL(request.url).pathname);
  if (file) return reviewerFile(request, env, secret, api, file[1], file[2]);
  const match = REVIEWER_CALL.exec(new URL(request.url).pathname);
  if (!match) return null;
  const [, post, call] = match;
  const token = await reviewerToken(request, secret, post);
  if (call === "mode") {
    if (token) return json(200, { mode: "reviewer", alsoAuthor: authorCookie });
    return authorCookie ? json(200, { mode: "author", alsoAuthor: true }) : json(401, { detail: "Open the draft from your link." });
  }
  if (call === "leave") {
    // Review finding (cross-site GET clears the cookie): it only sends a reviewer out of reviewer
    // view until they reopen their link; nothing is read, written or disclosed.
    return new Response(null, { status: 303, headers: {
      location: post, "cache-control": "no-store",
      "set-cookie": `${REVIEW_COOKIE}=; Path=${post}; Max-Age=0; HttpOnly; Secure; SameSite=Lax`,
    } });
  }
  if (call !== "session" && call !== "comments") return json(404, { detail: "Not found" });
  if (!token) return json(401, { detail: "Open the draft from your link." });
  if (!fromThisSite(request)) return json(403, { detail: CROSS_SITE });
  // Review finding (bridge bypass): the API is not told a post was published, so a reviewer who
  // calls the app's bridge with their raw link can still add to the archived round. That takes an
  // invited reviewer going around this site and adds only to the authors' archive, flagged by its time.
  if (request.method !== "GET" && !(await draftExists(request, env, post))) {
    return json(410, { detail: "This draft has been published, so it takes no more comments." });
  }
  return forward(request, env, `review/${call}`, token, api);
}

/** Author calls that share the draft: starting a round, and adding reviewers to the open one. */
const SHARES = /^reviews\/rounds(\/[A-Za-z0-9-]+\/members)?$/;

/** `/blog/drafts/_api/<rest>`: an author's call, with their draft cookie token as the bearer. A share first
 *  keeps the live build of its `post_path` as a version and tells the API which. */
export async function handleAuthorCall(request: Request, env: ReviewEnv, draftToken: string, api: typeof fetch): Promise<Response> {
  const rest = new URL(request.url).pathname.slice("/blog/drafts/_api/".length);
  if (!/^(reviews|comments)(\/[A-Za-z0-9-]+)*$/.test(rest)) return json(404, { detail: "Not found" });
  if (!draftToken) return json(401, { detail: "Sign in again to manage reviews." });
  if (!fromThisSite(request)) return json(403, { detail: CROSS_SITE });
  if (request.method !== "POST" || !SHARES.test(rest)) return forward(request, env, rest, draftToken, api);
  const text = await request.text();
  let body: Record<string, unknown> | null = null;
  try {
    body = JSON.parse(text) as Record<string, unknown>;
  } catch {
    // Not JSON: the API answers it as written.
  }
  if (body === null || typeof body !== "object" || typeof body.post_path !== "string") return forward(request, env, rest, draftToken, api, text);
  try {
    const version = await keepVersion(env, new URL(request.url).origin, body.post_path, draftToken, api);
    if (version) body.version_id = version;
  } catch (error) {
    return json(503, { detail: `This draft's build could not be kept for its reviewers (${(error as Error).message}). Try again.` });
  }
  return forward(request, env, rest, draftToken, api, JSON.stringify(body));
}
