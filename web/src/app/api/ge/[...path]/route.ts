import { withAuth } from "@workos-inc/authkit-nextjs";

import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { forwardAuthenticatedRequest } from "@/lib/api-transport";

async function handle(request: Request, context: { params: Promise<{ path: string[] }> }) {
  if (!workosEnabled()) return new Response(null, { status: 404 });
  const session = await withAuth();
  if (!session.user || !session.accessToken) return Response.json({ detail: "Sign-in required" }, {
    status: 401, headers: { "Cache-Control": "no-store" },
  });
  return forwardAuthenticatedRequest(request, (await context.params).path, authConfiguration(), session.accessToken);
}

export { handle as GET, handle as HEAD, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
