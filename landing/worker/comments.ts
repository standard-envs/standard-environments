// /api/blog-comments: a published post's public comments, read and posted through the app's
// /api/blog bridge, only for a post page this build publishes; a post is signed for that post.
import { forward, json, signedToken, type ReviewEnv } from "./reviews.ts";

/** Published post pages as `toPost` (src/lib/posts.ts) builds their hrefs: no dot segment, escape,
 * backslash or control character. */
const POST_PAGE = /^\/blog\/(?:notes\/)?(?!drafts\/|notes\/|topics\/)[^/_.%\\\x00-\x20\x7f][^/%\\\x00-\x20\x7f]*\/$/;
/** How long the API accepts the Worker's signature on one comment. */
const COMMENT_SECONDS = 60;

/** Whether `post` names a post page this build publishes, spelled the one way `toPost` writes it. */
async function published(post: string, request: Request, env: ReviewEnv): Promise<boolean> {
  const page = POST_PAGE.test(post) ? new URL(post, request.url) : null;
  // The page checked must be the post named; `%` is refused above, so any escape is URL's own.
  return Boolean(page && decodeURIComponent(page.pathname) === post && (await env.ASSETS.fetch(new Request(page))).ok);
}

/** Reads a post's comments, or posts one, when its post page is built and public. */
export async function handleComments(request: Request, env: ReviewEnv, api: typeof fetch = fetch): Promise<Response> {
  if (!env.APP_ORIGIN) return json(503, { detail: "Comments are not switched on yet." });
  const closed = () => json(404, { detail: "Comments are open only on published posts." });
  if (request.method === "GET") {
    if (!(await published(new URL(request.url).searchParams.get("post") ?? "", request, env))) return closed();
    return forward(request, env, "comments", "", api);
  }
  if (request.method !== "POST") return new Response("Method not allowed", { status: 405, headers: { allow: "GET, POST" } });
  // Review finding (no cross-site check): by design. A public comment carries no cookie or other credential
  // of the visitor's, so a post from another site can do only what anyone may do here directly; the
  // cross-site check guards the credentialed draft, review and author calls (fromThisSite in reviews.ts).
  const secret = env.BLOG_DRAFT_SECRET ?? "";
  if (new TextEncoder().encode(secret).length < 32) return json(503, { detail: "Comments are not switched on yet." });
  const text = await request.text();
  let post = "";
  try {
    post = String(JSON.parse(text)?.post ?? "");
  } catch {
    return json(400, { detail: "The comment could not be read. Reload the page and try again." });
  }
  if (!(await published(post, request, env))) return closed();
  // Only this Worker knows the post is built and published; the API stores a comment only with this signature.
  const now = Math.floor(Date.now() / 1000);
  const token = await signedToken({
    iss: "ge-blog-worker", aud: "ge-blog-comment", post, iat: now, exp: now + COMMENT_SECONDS, jti: crypto.randomUUID(),
  }, secret);
  return forward(new Request(request.url, { method: "POST", headers: { "content-type": "application/json" }, body: text }), env, "comments", token, api);
}
