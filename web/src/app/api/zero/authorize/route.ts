import { z } from "zod";
import { READ_KINDS } from "../../../../../../services/zero/src/kinds";
import { authorizationPageSelection, groupListSelection, runListSelection } from "../../../../../../services/zero/src/queries";
import { authConfiguration } from "@/lib/auth-config";
import { readBoundedBody } from "@/lib/request-limits";

export const dynamic = "force-dynamic";
const requestSchema = z.object({
  // The kinds a query names, from the registry the Zero handler fills its lists by.
  resources: z.array(z.object({ kind: z.enum(READ_KINDS.filter((row) => row.prefix).map((row) => row.kind) as [string, ...string[]]), id: z.uuid() }).strict()).max(100),
  pages: z.array(authorizationPageSelection).max(8).optional(),
  // A source's run group list, answered by the REST list's rule; Zero names at most 100 queries.
  group_lists: z.array(groupListSelection).max(100).optional(),
  // A runs query's custom benchmark scope, if any.
  run_lists: z.array(runListSelection).optional(),
}).strict();
const NO_STORE = { "Cache-Control": "no-store" };

/** Forward only the dedicated sync token and bounded resource, stored-page, group-list and runs selections to Python's authoritative verifier. */
export async function POST(request: Request): Promise<Response> {
  const authorization = request.headers.get("authorization");
  if (!authorization || authorization.length > 8192 || !/^Bearer [A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(authorization)) {
    return Response.json({ detail: "Sync token required" }, { status: 401, headers: NO_STORE });
  }
  let validated = false;
  try {
    const body = await readBoundedBody(request);
    if (body === null) return Response.json({ detail: "Request too large" }, { status: 413, headers: NO_STORE });
    const parsed = requestSchema.safeParse(JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body)));
    if (!parsed.success) return Response.json({ detail: "Invalid resources" }, { status: 400, headers: NO_STORE });
    validated = true;
    const response = await fetch(`${authConfiguration().upstream}/sync/authorize`, {
      method: "POST", headers: { Authorization: authorization, "Content-Type": "application/json" },
      body: JSON.stringify(parsed.data), cache: "no-store", signal: AbortSignal.timeout(10_000), redirect: "error",
    });
    return new Response(response.body, { status: response.status, headers: { ...NO_STORE, "Content-Type": "application/json" } });
  } catch {
    return Response.json({ detail: validated ? "Authorization unavailable" : "Invalid request" }, { status: validated ? 503 : 400, headers: NO_STORE });
  }
}
