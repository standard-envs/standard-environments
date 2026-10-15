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
export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico|api/ge/(?:harnesses/versions|bundles|skill-overlays|rounds/[^/]+/analyses|analyses|skill2env/sources/upload|uploads/[^/]+/files/\\d+)$).*)"],
};
