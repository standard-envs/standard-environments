import type { NextRequest } from "next/server";

import { authConfiguration, SIGN_IN_UNAVAILABLE, workosEnabled } from "@/lib/auth-config";
import { forwardDevHeaderRequest } from "@/lib/api-transport";
import { devUserFor, loopbackCaller } from "@/lib/dev-bridge";

/**
 * `workosEnabled()` throws for any backend other than `oidc`/local `dev_header`
 * (ticket 403), so passing the refusal below always means dev_header.
 */
async function handle(request: NextRequest, context: { params: Promise<{ path: string[] }> }) {
  // The proxy refuses the other paths first; an upload skips it, so this route refuses too.
  // A CLI's API key is refused with the rest: the production build's own route forwards keys
  // and sessions, with the helpers it shares from `api-transport.ts`.
  if (workosEnabled()) return Response.json({ detail: SIGN_IN_UNAVAILABLE }, {
    status: 503, headers: { "Cache-Control": "no-store" },
  });
  if (!loopbackCaller(request)) return Response.json({ detail: "The development identity bridge serves loopback callers only" }, {
    status: 403, headers: { "Cache-Control": "no-store" },
  });
  return forwardDevHeaderRequest(request, (await context.params).path, authConfiguration(), await devUserFor(request));
}

export { handle as GET, handle as HEAD, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
