import { getSignInUrl } from "@workos-inc/authkit-nextjs";
import { NextResponse, type NextRequest } from "next/server";

import { authConfiguration, safeReturnPath, workosEnabled } from "@/lib/auth-config";

export async function GET(request: NextRequest) {
  if (!workosEnabled()) return new Response(null, { status: 404 });
  const url = await getSignInUrl({
    redirectUri: `${authConfiguration().origin}/auth/callback`,
    returnTo: safeReturnPath(request.nextUrl.searchParams.get("returnTo")),
  });
  const response = NextResponse.redirect(url);
  response.headers.set("Cache-Control", "no-store");
  return response;
}
