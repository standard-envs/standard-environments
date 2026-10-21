import { withAuth } from "@workos-inc/authkit-nextjs";
import { cookies } from "next/headers";
import { NextResponse, type NextRequest } from "next/server";

import { forwardAuthenticatedRequest, forwardDevHeaderRequest } from "@/lib/api-transport";
import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { devUserCookieName } from "@/lib/identity-store";

const DRAFTS = "/blog/drafts/";
const NO_STORE = { "Cache-Control": "no-store" };

/** The public site whose drafts this hands off to; a local landing server overrides it. */
function publicSiteOrigin(): string {
  return new URL(process.env.GE_PUBLIC_SITE_ORIGIN ?? "https://general-environments.ai").origin;
}

/** A /blog/drafts/ path on the public site, or the drafts list for anything else. */
function draftReturn(value: string | null): string {
  if (!value || value.startsWith("//")) return DRAFTS;
  const url = new URL(value, "https://drafts.invalid");
  return url.origin === "https://drafts.invalid" && url.pathname.startsWith(DRAFTS) ? `${url.pathname}${url.search}` : DRAFTS;
}

/** A short plain-text answer that is never cached. */
const plain = (status: number, body: string) => new Response(body, { status, headers: { ...NO_STORE, "Content-Type": "text/plain; charset=utf-8" } });

/** Asks the API for a draft token as the caller: their WorkOS session, or the local development identity. */
async function draftToken(request: NextRequest, returnTo: string): Promise<Response> {
  const configuration = authConfiguration();
  // Minted here, not forwarded from the browser, so it carries the app's own Origin for the bridge's check.
  const call = new Request(`${configuration.origin}/api/ge/blog/draft-access`, {
    method: "POST", headers: { Origin: configuration.origin }, signal: request.signal,
  });
  if (workosEnabled()) {
    const back = `/blog/draft-access?return=${encodeURIComponent(returnTo)}`;
    const signIn = () => NextResponse.redirect(`${configuration.origin}/auth/start?returnTo=${encodeURIComponent(back)}`, { headers: NO_STORE });
    const session = await withAuth();
    if (!session.user || !session.accessToken) return signIn();
    const answer = await forwardAuthenticatedRequest(call, ["blog", "draft-access"], configuration, session.accessToken);
    // A 401 here is a session the API no longer accepts, so sign in again rather than retry.
    return answer.status === 401 ? signIn() : answer;
  }
  // TM-01, as in the API bridge: development identities answer loopback callers only.
  const host = (request.headers.get("host") ?? request.nextUrl.host).replace(/:\d+$/, "");
  if (!["localhost", "127.0.0.1", "[::1]"].includes(host)) return plain(403, "The development identity bridge serves loopback callers only.");
  const port = request.nextUrl.port;
  const devUserId = (await cookies()).get(devUserCookieName(port))?.value ?? "dev-contributor";
  return forwardDevHeaderRequest(call, ["blog", "draft-access"], configuration, devUserId);
}

/** Hands a signed-in admin or dev to the public site's drafts with a token the API signed. */
export async function GET(request: NextRequest): Promise<Response> {
  const returnTo = draftReturn(request.nextUrl.searchParams.get("return"));
  const answer = await draftToken(request, returnTo);
  if (answer.status >= 300 && answer.status < 400) return answer;
  if (answer.status === 403) return plain(403, "Drafts are visible to admins and devs only.");
  if (!answer.ok) return plain(answer.status === 503 ? 503 : 502, "Drafts are unavailable right now. Try again in a minute.");
  const { token } = (await answer.json()) as { token: string };
  const access = `${publicSiteOrigin()}${DRAFTS}_access?t=${encodeURIComponent(token)}&return=${encodeURIComponent(returnTo)}`;
  return NextResponse.redirect(access, { headers: NO_STORE });
}
