import { getSignInUrl } from "@workos-inc/authkit-nextjs";
import { NextResponse, type NextRequest } from "next/server";

import { authConfiguration, safeReturnPath, workosEnabled } from "@/lib/auth-config";

/** Redirect to WorkOS AuthKit sign-in, requesting `maxAge: 0` when `reauth=1`. */
export async function GET(request: NextRequest) {
  if (!workosEnabled()) return new Response(null, { status: 404 });
  const reauth = request.nextUrl.searchParams.get("reauth") === "1";
  const url = await getSignInUrl({
    redirectUri: `${authConfiguration().origin}/auth/callback`,
    returnTo: safeReturnPath(request.nextUrl.searchParams.get("returnTo")),
    ...(reauth ? { maxAge: 0 } : {}),
  });
  const response = NextResponse.redirect(url);
  response.headers.set("Cache-Control", "no-store");
  return response;
}
