import { z } from "zod";

import registry from "@/lib/page-reads.json";
import { usageViewer } from "@/lib/usage-viewer";

const NO_STORE = { "Cache-Control": "no-store" };
const path = z.string().regex(new RegExp(registry.page));
const view = z.string().regex(new RegExp(registry.view)).nullable();
const ms = z.number().finite().nonnegative();
const reasons = Object.keys(registry.reasons) as [keyof typeof registry.reasons, ...(keyof typeof registry.reasons)[]];
/** The two beacons `page-reads.ts` sends: a page's time to content, and a read that answered from REST. */
const beacon = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("load"), path, view, nav: z.enum(["hard", "soft"]), contentMs: ms, tokenMs: ms.nullable(), connectedMs: ms.nullable(), firstRowsMs: ms.nullable() }).strict(),
  z.object({ kind: z.literal("fallback"), path, view, read: z.string().regex(/^[A-Za-z][A-Za-z0-9.]*$/), reason: z.enum(reasons) }).strict(),
]);

/** Log one `page_load` or `read_fallback` line for the usage charts from the session this server already
 * holds, so a beacon calls no API and reads no database. */
export async function POST(request: Request): Promise<Response> {
  const user = await usageViewer(request);
  if (!user) return Response.json({ detail: "Sign-in required" }, { status: 401, headers: NO_STORE });
  const parsed = beacon.safeParse(await request.json().catch(() => null));
  if (!parsed.success) return Response.json({ detail: "Invalid beacon" }, { status: 400, headers: NO_STORE });
  const body = parsed.data;
  if (body.kind === "load") {
    console.info(`${registry.tags.load} ${JSON.stringify({ path: body.path, view: body.view, nav: body.nav, content_ms: body.contentMs, token_ms: body.tokenMs, connected_ms: body.connectedMs, first_rows_ms: body.firstRowsMs, user })}`);
  } else {
    console.info(`${registry.tags.fallback} ${JSON.stringify({ path: body.path, view: body.view, read: body.read, reason: body.reason, user })}`);
  }
  return new Response(null, { status: 204, headers: NO_STORE });
}
