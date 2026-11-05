import { withAuth } from "@workos-inc/authkit-nextjs";
import { z } from "zod";

import { workosEnabled } from "@/lib/auth-config";
import { devUserFor, loopbackCaller } from "@/lib/dev-bridge";

const NO_STORE = { "Cache-Control": "no-store" };
// Review finding (2026-11-05): no length cap on `path`. The proxy keeps only a body's first
// 10 MB (proxy.ts), a signed-in account can send that much to any bridge route, and a cap
// needs a measured reason, which there is none of; the shell sends a pathname of a few dozen
// bytes, and a signed-out caller is refused before the body is read.
/** A pathname alone: no query string or fragment reaches the log. */
const pageView = z.object({ path: z.string().regex(/^\/[^?#]*$/) }).strict();

/** The signed-in account a page view names: the WorkOS user id, or the dev bridge's user. */
async function viewer(request: Request): Promise<string | null> {
  if (workosEnabled()) return (await withAuth()).user?.id ?? null;
  return loopbackCaller(request) ? devUserFor(request) : null;
}

/** Log one `page_view` line for the usage charts from the session this server already
 * holds, so a page view calls no API and reads no database. */
export async function POST(request: Request): Promise<Response> {
  const user = await viewer(request);
  if (!user) return Response.json({ detail: "Sign-in required" }, { status: 401, headers: NO_STORE });
  const parsed = pageView.safeParse(await request.json().catch(() => null));
  if (!parsed.success) return Response.json({ detail: "Invalid page" }, { status: 400, headers: NO_STORE });
  console.info(`page_view ${JSON.stringify({ path: parsed.data.path, user })}`);
  return new Response(null, { status: 204, headers: NO_STORE });
}
