import { withAuth } from "@workos-inc/authkit-nextjs";
import { cookies } from "next/headers";

import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardDevHeaderRequest, presentedApiKey } from "@/lib/api-transport";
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

/**
 * `workosEnabled()` throws for any backend other than `oidc`/local `dev_header`
 * (ticket 403), so reaching the `else` branch below always means dev_header.
 */
async function handle(request: Request, context: { params: Promise<{ path: string[] }> }) {
  const oidc = workosEnabled();
  const path = (await context.params).path;

  if (oidc) {
    const session = await withAuth();
    // No session: a CLI's own ge-sk key passes through for the API to verify (TM-01).
    const apiKey = !session.user || !session.accessToken ? presentedApiKey(request) : null;
    if (apiKey) return forwardApiKeyRequest(request, path, authConfiguration(), apiKey);
    if (!session.user || !session.accessToken) return Response.json({ detail: "Sign-in required" }, {
      status: 401, headers: { "Cache-Control": "no-store" },
    });
    return forwardAuthenticatedRequest(request, path, authConfiguration(), session.accessToken);
  }

  if (!loopbackCaller(request)) return Response.json({ detail: "The development identity bridge serves loopback callers only" }, {
    status: 403, headers: { "Cache-Control": "no-store" },
  });
  const port = /:(\d+)$/.exec(callerHost(request))?.[1] ?? "";
  const devUserId = (await cookies()).get(devUserCookieName(port))?.value ?? "dev-contributor";
  return forwardDevHeaderRequest(request, path, authConfiguration(), devUserId);
}

export { handle as GET, handle as HEAD, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
