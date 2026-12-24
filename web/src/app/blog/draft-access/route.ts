import { NextResponse, type NextRequest } from "next/server";

import { forwardDevHeaderRequest } from "@/lib/api-transport";
import { authConfiguration, SIGN_IN_UNAVAILABLE, workosEnabled } from "@/lib/auth-config";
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

/** Asks the API for a draft token as the local development identity. */
async function draftToken(request: NextRequest): Promise<Response> {
  const configuration = authConfiguration();
  // Minted here, not forwarded from the browser, so it carries the app's own Origin for the bridge's check.
  const call = new Request(`${configuration.origin}/api/ge/blog/draft-access`, {
    method: "POST", headers: { Origin: configuration.origin }, signal: request.signal,
  });
  if (!loopbackCaller(request)) return plain(403, "The development identity bridge serves loopback callers only.");
  return forwardDevHeaderRequest(call, ["blog", "draft-access"], configuration, await devUserFor(request));
}

/** Hands an admin or dev to the public site's drafts with a token the API signed. */
export async function GET(request: NextRequest): Promise<Response> {
  if (workosEnabled()) return plain(503, SIGN_IN_UNAVAILABLE);
  const returnTo = draftReturn(request.nextUrl.searchParams.get("return"));
  const answer = await draftToken(request);
  if (answer.status === 401) return answer;
  if (answer.status === 403) return plain(403, "Drafts are visible to admins and devs only.");
  if (!answer.ok) return plain(answer.status === 503 ? 503 : 502, "Drafts are unavailable right now. Try again in a minute.");
  const { token } = (await answer.json()) as { token: string };
  // After the #, the token never reaches a server or its logs; the public site's page posts it.
  const access = `${publicSiteOrigin()}${DRAFTS}_access?return=${encodeURIComponent(returnTo)}#t=${encodeURIComponent(token)}`;
  return NextResponse.redirect(access, { headers: NO_STORE });
}
