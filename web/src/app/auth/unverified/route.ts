import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { NextResponse } from "next/server";

import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { verifiedIdentity } from "@/lib/auth-session";

function redirectTo(path: string): Response {
  const response = NextResponse.redirect(`${authConfiguration().origin}${path}`);
  response.headers.set("Cache-Control", "no-store");
  return response;
}

/** Ends a WorkOS session GE answers 401 for; a page render cannot clear its cookies. */
export async function GET() {
  if (!workosEnabled()) return new Response(null, { status: 404 });
  const session = await withAuth();
  if (!session.user || !session.accessToken) return redirectTo("/auth/sign-in");
  // Re-checked here so a link to this route cannot sign out an account GE still verifies.
  if (await verifiedIdentity(session) !== null) return redirectTo(DEFAULT_APP_PATH);
  const signedOut = "/auth/signed-out?reason=unverified";
  await signOut({ returnTo: `${authConfiguration().origin}${signedOut}` });
  return redirectTo(signedOut);
}
