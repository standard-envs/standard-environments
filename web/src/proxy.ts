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
  // api/workos/webhook, api/slack/interactions and api/github/review-runners are WorkOS,
  // Slack and GitHub calling with a signature and no session; the API checks each signature. LiteLLM's hook calls
  // api/internal/gateway/saved-keys with its token and no session; the API checks it.
  matcher: ["/((?!_next/static|_next/image|favicon.ico|icon$|opengraph-image$|api/zero/authorize$|api/blog/|api/workos/webhook$|api/slack/interactions$|api/github/review-runners$|api/internal/gateway/saved-keys$|api/ge/(?:harnesses/versions|bundles|docs/images|docs/videos|skill-overlays|rounds/[^/]+/analyses|analyses|skill2env/sources/upload|uploads/[^/]+/files/\\d+)$).*)"],
};
