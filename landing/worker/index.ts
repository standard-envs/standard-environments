// The ge-coming-soon Worker: /api/contact, /api/blog-comments and /blog/drafts run here, every other path is a static asset from dist/.
import { handleComments } from "./comments.ts";
import { handleContact, type ContactEnv } from "./contact.ts";
import { DRAFTS_PREFIX, handleDrafts, type DraftsEnv } from "./drafts.ts";
import { keptAsset } from "./reviews.ts";

interface Env extends ContactEnv, DraftsEnv {}

export default {
  /** Routes the contact and comment endpoints and the draft gate, and hands everything else to the assets binding. */
  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/contact") return handleContact(request, env);
    if (pathname === "/api/blog-comments") return handleComments(request, env);
    // Encoded, doubled or dotted forms (/blog/%64rafts/, /blog//drafts/) are 307'd to the canonical
    // /blog/drafts/ path before any asset is served (probed under wrangler dev), so they land here too.
    if (pathname === DRAFTS_PREFIX || pathname.startsWith(`${DRAFTS_PREFIX}/`)) return handleDrafts(request, env);
    // Cloudflare runs this only when no live asset matched: a kept build's file a later deploy dropped.
    return (await keptAsset(env, pathname)) ?? env.ASSETS.fetch(request);
  },
};
