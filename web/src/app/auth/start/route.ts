import { getSignInUrl, getSignUpUrl } from "@workos-inc/authkit-nextjs";
import { NextResponse, type NextRequest } from "next/server";

import { authConfiguration, safeReturnPath, workosEnabled } from "@/lib/auth-config";

/** Start WorkOS sign-in or sign-up; reauthentication always requests a fresh sign-in. */
export async function GET(request: NextRequest) {
  if (!workosEnabled()) return new Response(null, { status: 404 });
  const reauth = request.nextUrl.searchParams.get("reauth") === "1";
  const options = {
    redirectUri: `${authConfiguration().origin}/auth/callback`,
    returnTo: safeReturnPath(request.nextUrl.searchParams.get("returnTo")),
  };
  const url = !reauth && request.nextUrl.searchParams.get("screen") === "sign-up"
    ? await getSignUpUrl(options)
    : await getSignInUrl({ ...options, ...(reauth ? { maxAge: 0 } : {}) });
  const response = NextResponse.redirect(url);
  response.headers.set("Cache-Control", "no-store");
  return response;
}
