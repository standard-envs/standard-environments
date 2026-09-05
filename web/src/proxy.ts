import { authkitProxy } from "@workos-inc/authkit-nextjs";
import { NextResponse, type NextRequest, type NextFetchEvent } from "next/server";

import { workosEnabled, authConfiguration } from "@/lib/auth-config";

export function proxy(request: NextRequest, event: NextFetchEvent) {
  if (!workosEnabled()) return NextResponse.next();
  const { origin } = authConfiguration();
  return authkitProxy({ redirectUri: `${origin}/auth/callback`, eagerAuth: true })(request, event);
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"] };
