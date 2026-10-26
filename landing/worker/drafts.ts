// /blog/drafts/: served only to the holder of a token the API signed for an admin or dev,
// or, for one draft, to a reviewer whose link the API still has on (worker/reviews.ts).
import { CROSS_SITE, fromThisSite, handleAuthorCall, handleHandoff, handleReviewerCall, reviewerPage, verifiedClaims, type ReviewEnv } from "./reviews.ts";

export type DraftsEnv = ReviewEnv;

export const DRAFTS_PREFIX = "/blog/drafts";
const COOKIE = "ge_drafts";
const AUDIENCE = "ge-blog-drafts";
const text = new TextEncoder();

/** The token's expiry in seconds when its HS256 signature, audience, issuer and expiry all hold, else null. */
async function verifiedExpiry(token: string, secret: string, nowSeconds: number): Promise<number | null> {
  const claims = await verifiedClaims(token, secret);
  const fresh = claims?.aud === AUDIENCE && typeof claims.exp === "number" && claims.exp > nowSeconds;
  return fresh ? (claims.exp as number) : null;
}

/** The value of one cookie on the request, or "". */
function cookie(request: Request, name: string): string {
  for (const part of (request.headers.get("cookie") ?? "").split(";")) {
    const [key, ...value] = part.trim().split("=");
    if (key === name) return value.join("=");
  }
  return "";
}

/** A return target inside /blog/drafts/ on this site, or the drafts list. */
function draftPath(value: string | null): string {
  const url = new URL(value ?? "", "https://drafts.invalid");
  const inside = url.origin === "https://drafts.invalid" && url.pathname.startsWith(`${DRAFTS_PREFIX}/`) && !value?.startsWith("//");
  return inside ? `${url.pathname}${url.search}` : `${DRAFTS_PREFIX}/`;
}

/** A short plain-text page that is never cached. */
const plain = (status: number, body: string, headers: Record<string, string> = {}) =>
  new Response(body, { status, headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store", ...headers } });

/** The access page: moves the token from the URL fragment into a form POST to this same URL. */
function accessPage(): Response {
  const page = `<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex"><title>Opening draft</title>
<form method="post"><input type="hidden" name="t"></form><p id="m">Opening the draft…</p>
<script>
const t = new URLSearchParams(location.hash.slice(1)).get("t");
history.replaceState(null, "", location.pathname + location.search);
if (t) { document.forms[0].t.value = t; document.forms[0].submit(); }
else document.getElementById("m").textContent = "This draft link is not valid. Open the draft again to sign in.";
</script>`;
  // same-origin, not no-referrer: the form POST must carry this site's Origin for fromThisSite.
  return new Response(page, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "referrer-policy": "same-origin" } });
}

/** Serves /blog/drafts/* to a valid token holder or a draft's reviewer, turns access and review links into cookies,
 *  passes review calls to the app, and sends everyone else to sign in. */
export async function handleDrafts(request: Request, env: DraftsEnv, now: () => number = Date.now, api: typeof fetch = fetch): Promise<Response> {
  const secret = env.BLOG_DRAFT_SECRET ?? "";
  if (text.encode(secret).length < 32 || !env.APP_ORIGIN) return plain(503, "Drafts are not switched on yet.");
  const url = new URL(request.url);
  const nowSeconds = Math.floor(now() / 1000);

  if (url.pathname === `${DRAFTS_PREFIX}/_access`) {
    // The token arrives after the #, which no server, log or Referer sees; the page posts it here.
    if (request.method !== "POST") return accessPage();
    if (!fromThisSite(request)) return plain(403, CROSS_SITE);
    // No body cap here: Cloudflare bounds request bodies and isolate memory, and no measured
    // problem calls for a smaller limit on this one short form.
    const token = String((await request.formData().catch(() => null))?.get("t") ?? "");
    const expires = await verifiedExpiry(token, secret, nowSeconds);
    if (expires === null) return plain(403, "This draft link has expired or is not valid. Open the draft again to sign in.");
    return plain(303, "", {
      location: draftPath(url.searchParams.get("return")),
      "set-cookie": `${COOKIE}=${token}; Path=${DRAFTS_PREFIX}; Max-Age=${expires - nowSeconds}; HttpOnly; Secure; SameSite=Lax`,
    });
  }

  if (url.pathname === `${DRAFTS_PREFIX}/_review`) return handleHandoff(request, env, secret, api);
  const draftToken = (await verifiedExpiry(cookie(request, COOKIE), secret, nowSeconds)) !== null ? cookie(request, COOKIE) : "";
  if (url.pathname.startsWith(`${DRAFTS_PREFIX}/_api/`)) return handleAuthorCall(request, env, draftToken, api);
  const answered = (await handleReviewerCall(request, env, secret, Boolean(draftToken), api))
    ?? (await reviewerPage(request, env, secret, Boolean(draftToken), api));
  if (answered) return answered;

  if (draftToken) {
    const asset = await env.ASSETS.fetch(request);
    const response = new Response(asset.body, asset);
    response.headers.set("cache-control", "private, no-store");
    return response;
  }
  const signIn = `${env.APP_ORIGIN}/blog/draft-access?return=${encodeURIComponent(`${url.pathname}${url.search}`)}`;
  return plain(302, "", { location: signIn });
}
