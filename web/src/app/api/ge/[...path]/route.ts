import { withAuth } from "@workos-inc/authkit-nextjs";
import { cookies } from "next/headers";

import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { forwardAuthenticatedRequest, forwardDevHeaderRequest } from "@/lib/api-transport";
import { DEV_USER_COOKIE } from "@/lib/identity-store";

/**
 * `workosEnabled()` throws for any backend other than `oidc`/local `dev_header`
 * (ticket 403), so reaching the `else` branch below always means dev_header.
 */
async function handle(request: Request, context: { params: Promise<{ path: string[] }> }) {
  const oidc = workosEnabled();
  const path = (await context.params).path;

  if (oidc) {
    const session = await withAuth();
    if (!session.user || !session.accessToken) return Response.json({ detail: "Sign-in required" }, {
      status: 401, headers: { "Cache-Control": "no-store" },
    });
    return forwardAuthenticatedRequest(request, path, authConfiguration(), session.accessToken);
  }

  const devUserId = (await cookies()).get(DEV_USER_COOKIE)?.value ?? "dev-contributor";
  return forwardDevHeaderRequest(request, path, authConfiguration(), devUserId);
}

export { handle as GET, handle as HEAD, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
