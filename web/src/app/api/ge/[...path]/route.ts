import { authkit, withAuth } from "@workos-inc/authkit-nextjs";
import { cookies } from "next/headers";
import type { NextRequest } from "next/server";

import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardDevHeaderRequest, isUploadRoute, presentedApiKey } from "@/lib/api-transport";
import { devUserCookieName } from "@/lib/identity-store";

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** TM-01: the dev bridge answers loopback callers only; `next dev -H 127.0.0.1` is the first fence. */
function loopbackCaller(request: Request): boolean {
  return LOOPBACK_HOSTS.has(callerHost(request).replace(/:\d+$/, ""));
}

/** The host and port the browser addressed, which is the origin its identity belongs to. */
function callerHost(request: Request): string {
  return request.headers.get("host") ?? new URL(request.url).host;
}

/** AuthKit's sign-in verifier cookie: only a redirect to sign-in needs it, as in the proxy. */
const PKCE_COOKIE = "wos-auth-verifier";

/**
 * The WorkOS session for a path the proxy skips (uploads), read from the cookie here; the
 * proxy's cookie writes (a refreshed or a cleared session) go on this route's response.
 */
async function uploadSession(request: NextRequest) {
  const { session, headers } = await authkit(request, { redirectUri: `${authConfiguration().origin}/auth/callback` });
  const written = headers.getSetCookie().filter((cookie) => !cookie.startsWith(PKCE_COOKIE));
  // Sent when the upload is answered, as the proxy's were: a refresh spends the old token
  // at the start either way, so a concurrent request may still see the old cookie.
  /** Adds the session cookies AuthKit wrote to *response*. */
  const keep = (response: Response) => {
    for (const cookie of written) response.headers.append("Set-Cookie", cookie);
    return response;
  };
  return { session, keep };
}

/** The proxy already wrote this request's cookies, so its response passes unchanged. */
const unchanged = (response: Response) => response;

/**
 * `workosEnabled()` throws for any backend other than `oidc`/local `dev_header`
 * (ticket 403), so reaching the `else` branch below always means dev_header.
 */
async function handle(request: NextRequest, context: { params: Promise<{ path: string[] }> }) {
  const oidc = workosEnabled();
  const path = (await context.params).path;

  if (oidc) {
    const { session, keep } = isUploadRoute(path)
      ? await uploadSession(request)
      : { session: await withAuth(), keep: unchanged };
    // No session: a CLI's own ge-sk key passes through for the API to verify (TM-01).
    const apiKey = !session.user || !session.accessToken ? presentedApiKey(request) : null;
    if (apiKey) return keep(await forwardApiKeyRequest(request, path, authConfiguration(), apiKey));
    if (!session.user || !session.accessToken) return keep(Response.json({ detail: "Sign-in required" }, {
      status: 401, headers: { "Cache-Control": "no-store" },
    }));
    return keep(await forwardAuthenticatedRequest(request, path, authConfiguration(), session.accessToken));
  }

  if (!loopbackCaller(request)) return Response.json({ detail: "The development identity bridge serves loopback callers only" }, {
    status: 403, headers: { "Cache-Control": "no-store" },
  });
  const port = /:(\d+)$/.exec(callerHost(request))?.[1] ?? "";
  const devUserId = (await cookies()).get(devUserCookieName(port))?.value ?? "dev-contributor";
  return forwardDevHeaderRequest(request, path, authConfiguration(), devUserId);
}

export { handle as GET, handle as HEAD, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
