// /blog/drafts/: served only to the holder of a token the API signed for an admin or dev.

export interface DraftsEnv {
  BLOG_DRAFT_SECRET?: string;
  APP_ORIGIN?: string;
  ASSETS: { fetch(request: Request): Promise<Response> };
}

export const DRAFTS_PREFIX = "/blog/drafts";
const COOKIE = "ge_drafts";
const AUDIENCE = "ge-blog-drafts";
const ISSUER = "ge-api";
const text = new TextEncoder();

/** Decodes base64url text to bytes; throws on characters outside the alphabet. */
function fromBase64Url(value: string): Uint8Array<ArrayBuffer> {
  const binary = atob(value.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(value.length / 4) * 4, "="));
  return Uint8Array.from(binary, (c) => c.charCodeAt(0));
}

/** The token's expiry in seconds when its HS256 signature, audience, issuer and expiry all hold, else null. */
async function verifiedExpiry(token: string, secret: string, nowSeconds: number): Promise<number | null> {
  const [head, body, signature, extra] = token.split(".");
  if (!head || !body || !signature || extra !== undefined) return null;
  try {
    if (JSON.parse(new TextDecoder().decode(fromBase64Url(head))).alg !== "HS256") return null;
    const key = await crypto.subtle.importKey("raw", text.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
    if (!(await crypto.subtle.verify("HMAC", key, fromBase64Url(signature), text.encode(`${head}.${body}`)))) return null;
    const claims = JSON.parse(new TextDecoder().decode(fromBase64Url(body)));
    const fresh = claims.aud === AUDIENCE && claims.iss === ISSUER && typeof claims.exp === "number" && claims.exp > nowSeconds;
    return fresh ? claims.exp : null;
  } catch {
    return null;
  }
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
  return new Response(page, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "referrer-policy": "no-referrer" } });
}

/** Serves /blog/drafts/* to a valid token holder, turns an access link into a cookie, and sends everyone else to sign in. */
export async function handleDrafts(request: Request, env: DraftsEnv, now: () => number = Date.now): Promise<Response> {
  const secret = env.BLOG_DRAFT_SECRET ?? "";
  if (text.encode(secret).length < 32 || !env.APP_ORIGIN) return plain(503, "Drafts are not switched on yet.");
  const url = new URL(request.url);
  const nowSeconds = Math.floor(now() / 1000);

  if (url.pathname === `${DRAFTS_PREFIX}/_access`) {
    // The token arrives after the #, which no server, log or Referer sees; the page posts it here.
    if (request.method !== "POST") return accessPage();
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

  if ((await verifiedExpiry(cookie(request, COOKIE), secret, nowSeconds)) !== null) {
    const asset = await env.ASSETS.fetch(request);
    const response = new Response(asset.body, asset);
    response.headers.set("cache-control", "private, no-store");
    return response;
  }
  const signIn = `${env.APP_ORIGIN}/blog/draft-access?return=${encodeURIComponent(`${url.pathname}${url.search}`)}`;
  return plain(302, "", { location: signIn });
}
