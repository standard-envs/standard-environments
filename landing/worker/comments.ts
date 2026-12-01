// /api/blog-comments: a published post's public comments, read and posted through the app's
// /api/blog bridge, only for a post page this build publishes; a post is signed for that post.
import { CROSS_SITE, forward, fromThisSite, json, signedToken, type ReviewEnv } from "./reviews.ts";

/** Published post pages as `toPost` (src/lib/posts.ts) builds their hrefs: no dot segment, escape,
 * backslash or control character. */
const POST_PAGE = /^\/blog\/(?:notes\/)?(?!drafts\/|notes\/|topics\/)[^/_.%\\\x00-\x20\x7f][^/%\\\x00-\x20\x7f]*\/$/;
/** How long the API accepts the Worker's signature on one comment. */
const COMMENT_SECONDS = 60;
const COMMENT_REQUEST_BYTES = 64 * 1024;

/** Read at most 64 KiB, cancelling an oversized stream before joining or decoding it. */
async function commentText(request: Request): Promise<string | null> {
  const length = request.headers.get("content-length") ?? "";
  if (/^\d+$/.test(length) && Number(length) > COMMENT_REQUEST_BYTES) {
    await request.body?.cancel();
    return null;
  }
  const reader = request.body?.getReader();
  if (!reader) return "";
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > COMMENT_REQUEST_BYTES) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const body = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
  return new TextDecoder().decode(body);
}

/** HMAC the edge-provided client IP; visitor headers and raw addresses never reach the app. */
async function clientKey(request: Request, secret: string): Promise<string | null> {
  const ip = request.headers.get("cf-connecting-ip");
  if (!ip || ip.length > 45) return null;
  let normalized: string;
  if (ip.includes(":")) {
    try { normalized = new URL(`http://[${ip}]/`).hostname; } catch { return null; }
  } else {
    if (!/^(?:\d{1,3}\.){3}\d{1,3}$/.test(ip) || ip.split(".").some(
      /** Rejects an IPv4 octet outside its one-byte range. */ (part) => Number(part) > 255,
    )) return null;
    normalized = ip.split(".").map(Number).join(".");
  }
  const text = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", text.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const bytes = new Uint8Array(await crypto.subtle.sign("HMAC", key, text.encode(`ge:blog-comment-client:${normalized}`)));
  return Array.from(bytes, /** Formats each HMAC byte as two lowercase hexadecimal digits. */
    (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Whether `post` names a post page this build publishes, spelled the one way `toPost` writes it. */
async function published(post: string, request: Request, env: ReviewEnv): Promise<boolean> {
  const page = post.length <= 512 && POST_PAGE.test(post) ? new URL(post, request.url) : null;
  // The page checked must be the post named; `%` is refused above, so any escape is URL's own.
  return Boolean(page && decodeURIComponent(page.pathname) === post && (await env.ASSETS.fetch(new Request(page))).ok);
}

/** Reads a post's comments, or posts one, when its post page is built and public. */
export async function handleComments(request: Request, env: ReviewEnv, api: typeof fetch = fetch): Promise<Response> {
  if (!env.APP_ORIGIN) return json(503, { detail: "Comments are not switched on yet." });
  const closed = () => json(404, { detail: "Comments are open only on published posts." });
  if (request.method === "GET") {
    const posts = new URL(request.url).searchParams.getAll("post");
    if (posts.length !== 1 || !(await published(posts[0], request, env))) return closed();
    return forward(request, env, "comments", "", api);
  }
  if (request.method !== "POST") return new Response("Method not allowed", { status: 405, headers: { allow: "GET, POST" } });
  // A cross-site page must not spend a visitor's IP quota by posting through their browser.
  if (!fromThisSite(request)) return json(403, { detail: CROSS_SITE });
  const secret = env.BLOG_DRAFT_SECRET ?? "";
  if (new TextEncoder().encode(secret).length < 32) return json(503, { detail: "Comments are not switched on yet." });
  const text = await commentText(request);
  if (text === null) return json(413, { detail: "Comment requests must be at most 64 KiB." });
  let post = "";
  try {
    post = String(JSON.parse(text)?.post ?? "");
  } catch {
    return json(400, { detail: "The comment could not be read. Reload the page and try again." });
  }
  if (!(await published(post, request, env))) return closed();
  const client = await clientKey(request, secret);
  if (!client) return json(503, { detail: "Comments need a trusted client address. Please try again later." });
  // Only this Worker knows the post is built and published; the API stores a comment only with this signature.
  const now = Math.floor(Date.now() / 1000);
  const token = await signedToken({
    iss: "ge-blog-worker", aud: "ge-blog-comment-v2", post, client, iat: now, exp: now + COMMENT_SECONDS, jti: crypto.randomUUID(),
  }, secret);
  const response = await forward(new Request(request.url, { method: "POST", headers: { "content-type": "application/json" }, body: text }), env, "comments", token, api);
  if (response.status === 401) {
    await response.body?.cancel();
    return json(503, { detail: "Comments are temporarily unavailable. Please try again later." });
  }
  return response;
}
