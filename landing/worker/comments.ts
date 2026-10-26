// /api/blog-comments: a published post's public comments, read and posted through the app's
// /api/blog bridge with no credential; a post is passed on only for a post page that exists.
import { forward, type ReviewEnv } from "./reviews.ts";

/** Published post pages as `toPost` (src/lib/posts.ts) builds their hrefs. */
const POST_PAGE = /^\/blog\/(?:notes\/)?(?!drafts\/|notes\/|topics\/)[^/_][^/]*\/$/;

/** A JSON answer that is never cached. */
const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" } });

/** Reads a post's comments, or posts one when its post page is built and public. */
export async function handleComments(request: Request, env: ReviewEnv, api: typeof fetch = fetch): Promise<Response> {
  if (!env.APP_ORIGIN) return json(503, { detail: "Comments are not switched on yet." });
  if (request.method === "GET") return forward(request, env, "comments", "", api);
  if (request.method !== "POST") return new Response("Method not allowed", { status: 405, headers: { allow: "GET, POST" } });
  const text = await request.text();
  let post = "";
  try {
    post = String(JSON.parse(text)?.post ?? "");
  } catch {
    return json(400, { detail: "The comment could not be read. Reload the page and try again." });
  }
  if (!POST_PAGE.test(post) || !(await env.ASSETS.fetch(new Request(new URL(post, request.url)))).ok) {
    return json(404, { detail: "Comments are open only on published posts." });
  }
  return forward(new Request(request.url, { method: "POST", headers: { "content-type": "application/json" }, body: text }), env, "comments", "", api);
}
