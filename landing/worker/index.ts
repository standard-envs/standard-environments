// The ge-coming-soon Worker: /api/contact and /blog/drafts run here, every other path is a static asset from dist/.
import { handleContact, type ContactEnv } from "./contact.ts";
import { DRAFTS_PREFIX, handleDrafts, type DraftsEnv } from "./drafts.ts";

interface Env extends ContactEnv, DraftsEnv {}

export default {
  /** Routes the contact endpoint and the draft gate, and hands everything else to the assets binding. */
  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (pathname === "/api/contact") return handleContact(request, env);
    // Encoded, doubled or dotted forms (/blog/%64rafts/, /blog//drafts/) are 307'd to the canonical
    // /blog/drafts/ path before any asset is served (probed under wrangler dev), so they land here too.
    if (pathname === DRAFTS_PREFIX || pathname.startsWith(`${DRAFTS_PREFIX}/`)) return handleDrafts(request, env);
    return env.ASSETS.fetch(request);
  },
};
