import { withAuth } from "@workos-inc/authkit-nextjs";
import { NextResponse, type NextRequest } from "next/server";

import { forwardAuthenticatedRequest, forwardDevHeaderRequest } from "@/lib/api-transport";
import { authConfiguration, workosEnabled } from "@/lib/auth-config";
import { devUserFor, loopbackCaller } from "@/lib/dev-bridge";
import { LANDING_ORIGIN } from "@/lib/site";

const DRAFTS = "/blog/drafts/";
const NO_STORE = { "Cache-Control": "no-store" };

/** The public site whose drafts this hands off to; a local landing server overrides it. */
function publicSiteOrigin(): string {
  return new URL(process.env.GE_PUBLIC_SITE_ORIGIN ?? LANDING_ORIGIN).origin;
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
    /** Sends the browser through sign-in and back here; `retry` marks the pass after a refused session. */
    const signIn = (retry = "") => NextResponse.redirect(`${configuration.origin}/auth/start?returnTo=${encodeURIComponent(back + retry)}`, { headers: NO_STORE });
    const session = await withAuth();
    if (!session.user || !session.accessToken) return signIn();
    const answer = await forwardAuthenticatedRequest(call, ["blog", "draft-access"], configuration, session.accessToken);
    if (answer.status !== 401) return answer;
    // A refused session signs in once more; refused again (say, a deactivated account), it stops.
    if (request.nextUrl.searchParams.get("retry") === "1") return plain(401, "This account was not accepted. Try to sign out and sign in again.");
    return signIn("&retry=1");
  }
  if (!loopbackCaller(request)) return plain(403, "The development identity bridge serves loopback callers only.");
  return forwardDevHeaderRequest(call, ["blog", "draft-access"], configuration, await devUserFor(request));
}

/** Hands a signed-in admin or dev to the public site's drafts with a token the API signed. */
export async function GET(request: NextRequest): Promise<Response> {
  const returnTo = draftReturn(request.nextUrl.searchParams.get("return"));
  const answer = await draftToken(request, returnTo);
  if (answer.status >= 300 && answer.status < 400) return answer;
  if (answer.status === 401) return answer;
  if (answer.status === 403) return plain(403, "Drafts are visible to admins and devs only.");
  if (!answer.ok) return plain(answer.status === 503 ? 503 : 502, "Drafts are unavailable right now. Try again in a minute.");
  const { token } = (await answer.json()) as { token: string };
  // After the #, the token never reaches a server or its logs; the public site's page posts it.
  const access = `${publicSiteOrigin()}${DRAFTS}_access?return=${encodeURIComponent(returnTo)}#t=${encodeURIComponent(token)}`;
  return NextResponse.redirect(access, { headers: NO_STORE });
}
