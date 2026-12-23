import { authkitProxy } from "@workos-inc/authkit-nextjs";
import { NextResponse, NextRequest, type NextFetchEvent } from "next/server";

import { workosEnabled, authConfiguration } from "@/lib/auth-config";

export function proxy(request: NextRequest, event: NextFetchEvent) {
  if (!workosEnabled()) return NextResponse.next();
  const { origin } = authConfiguration();
  const headers = new Headers(request.headers);
  headers.set("x-ge-return-to", `${request.nextUrl.pathname}${request.nextUrl.search}`);
  const authRequest = new NextRequest(request, { headers });
  return authkitProxy({ redirectUri: `${origin}/auth/callback` })(authRequest, event);
}

// Next buffers a proxied body and keeps only its first 10 MB, so the bridge's upload routes
// (`isUploadRoute`; a literal, as Next reads it at build time) skip the proxy and stream.
// The tab icon and link-preview card skip it (crawlers fetch them signed out), as does
// api/blog/, the public site's Worker, which presents its own token or none.
export const config = {
  // WorkOS, Stripe, Slack and GitHub sign their deliveries; LiteLLM brings its own
  // token, and the refinement service and its jobs a Google identity.
  matcher: ["/((?!_next/static|_next/image|favicon.ico|icon$|opengraph-image$|api/blog/|api/workos/webhook$|api/stripe/webhook$|api/slack/interactions$|api/github/review-runners$|api/github/repo-sources$|api/internal/gateway/(?:saved-keys|record-switch)$|api/internal/refinement/(?:jobs|notices|jobs/[0-9a-f-]{36}/(?:github-token|finish|notices|run|roles/[a-z0-9_-]+/(?:access|sign-in))|workflows/[0-9a-f-]{36}/github-token)$|api/cli-proxy/[0-9a-f-]{36}/v1/[a-z_/]+$|api/cli-proxy/[0-9a-f-]{36}/v1beta/models/[a-zA-Z0-9][a-zA-Z0-9._-]*:(?:generateContent|streamGenerateContent|countTokens)$|api/ge/(?:harnesses/versions|mcp-catalog/servers|bundles|docs/images|docs/videos|skill-overlays|rounds/[^/]+/analyses|analyses|workflows/[^/]+/batches|uploads/[^/]+/files/\\d+|sandbox-setups|sandbox-setups/[^/]+/revisions)$).*)"],
};
