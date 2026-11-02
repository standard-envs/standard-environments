// The ge-coming-soon Worker: the landing page's counts, /api/contact, /api/blog-comments and /blog/drafts run here,
// every other path is a static asset from dist/.
import { handleComments } from "./comments.ts";
import { handleContact, type ContactEnv } from "./contact.ts";
import { landingPage, type CountsEnv } from "./counts.ts";
import { DRAFTS_PREFIX, handleDrafts, type DraftsEnv } from "./drafts.ts";
import { smtpSender, type SmtpEnv } from "./smtp.ts";

interface Env extends ContactEnv, CountsEnv, DraftsEnv, SmtpEnv {}

export default {
  /** Routes the landing page, the contact and comment endpoints and the draft gate; the assets binding serves the rest. */
  async fetch(request: Request, env: Env): Promise<Response> {
    const { pathname } = new URL(request.url);
    if (pathname === "/" && (request.method === "GET" || request.method === "HEAD")) return landingPage(request, env, fetch);
    if (pathname === "/api/contact") return handleContact(request, { ...env, CONTACT_EMAIL: smtpSender(env) });
    if (pathname === "/api/blog-comments") return handleComments(request, env);
    // Encoded, doubled or dotted forms (/blog/%64rafts/, /blog//drafts/) are 307'd to the canonical
    // /blog/drafts/ path before any asset is served (probed under wrangler dev), so they land here too.
    if (pathname === DRAFTS_PREFIX || pathname.startsWith(`${DRAFTS_PREFIX}/`)) return handleDrafts(request, env);
    return env.ASSETS.fetch(request);
  },
};
