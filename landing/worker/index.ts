// The se-landing Worker: the landing page's counts, the benchmarks catalog, /api/contact, /api/blog-comments and
// /blog/drafts run here, every other path is a static asset from dist/.
import { benchmarksPage, type BenchmarksEnv } from "./benchmarks.ts";
import { handleComments } from "./comments.ts";
import { handleContact, type ContactEnv } from "./contact.ts";
import { landingPage, type CountsEnv } from "./counts.ts";
import { DRAFTS_PREFIX, handleDrafts, type DraftsEnv } from "./drafts.ts";
import { smtpSender, type SmtpEnv } from "./smtp.ts";

interface Env extends BenchmarksEnv, ContactEnv, CountsEnv, DraftsEnv, SmtpEnv {}

const NOT_FOUND_PATHS = new Set(["/404", "/404/", "/404.html"]);

/** Serves the built 404 page with HTTP 404 status, stripping conditional headers so stale 200s never become 304. */
async function notFoundPage(request: Request, env: Env): Promise<Response> {
  const asset = await env.ASSETS.fetch(new Request(new URL("/404", request.url), { method: request.method }));
  return new Response(request.method === "HEAD" ? null : asset.body, { status: 404, headers: asset.headers });
}

export default {
  /** Routes the landing page, the benchmarks catalog, direct 404 paths, the contact and comment endpoints and the draft gate. */
  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    const read = request.method === "GET" || request.method === "HEAD";
    if (pathname === "/" && read) return landingPage(request, env);
    if (pathname === "/benchmarks/" && read) return benchmarksPage(request, env);
    if (NOT_FOUND_PATHS.has(pathname) && read) return notFoundPage(request, env);
    if (pathname === "/api/contact") return handleContact(request, { ...env, CONTACT_EMAIL: smtpSender(env) });
    if (pathname === "/api/blog-comments") return handleComments(request, env);
    // Encoded, doubled or dotted forms (/blog/%64rafts/, /blog//drafts/) are 307'd to the canonical
    // /blog/drafts/ path before any asset is served (probed under wrangler dev), so they land here too.
    if (pathname === DRAFTS_PREFIX || pathname.startsWith(`${DRAFTS_PREFIX}/`)) return handleDrafts(request, env);
    return env.ASSETS.fetch(request);
  },
};
