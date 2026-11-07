import { z } from "zod";
import { READ_KINDS } from "../../../../../../services/zero/src/kinds";
import { groupListArgs, pageSelection } from "../../../../../../services/zero/src/queries";
import { authConfiguration } from "@/lib/auth-config";
import { MAX_BODY_BYTES } from "@/lib/request-limits";

export const dynamic = "force-dynamic";
const requestSchema = z.object({
  // The kinds a query names, from the registry the Zero handler fills its lists by.
  resources: z.array(z.object({ kind: z.enum(READ_KINDS.filter((row) => row.prefix).map((row) => row.kind) as [string, ...string[]]), id: z.uuid() }).strict()).max(100),
  pages: z.array(pageSelection).max(8).optional(),
  // A source's run group list, answered by the REST list's rule; Zero names at most 100 queries.
  group_lists: z.array(groupListArgs).max(100).optional(),
}).strict();
const NO_STORE = { "Cache-Control": "no-store" };

/** Forward only the dedicated sync token and bounded resource, stored-page and group-list selections to Python's authoritative verifier. */
export async function POST(request: Request): Promise<Response> {
  const authorization = request.headers.get("authorization");
  if (!authorization || authorization.length > 8192 || !/^Bearer [A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(authorization)) {
    return Response.json({ detail: "Sync token required" }, { status: 401, headers: NO_STORE });
  }
  if (Number(request.headers.get("content-length")) > MAX_BODY_BYTES) return Response.json({ detail: "Request too large" }, { status: 413, headers: NO_STORE });
  const reader = request.body?.getReader();
  if (!reader) return Response.json({ detail: "Invalid request" }, { status: 400, headers: NO_STORE });
  const parts: Uint8Array[] = [];
  let bytes = 0;
  let validated = false;
  try {
    while (true) {
      const part = await reader.read();
      if (part.done) break;
      bytes += part.value.byteLength;
      if (bytes > MAX_BODY_BYTES) {
        await reader.cancel();
        return Response.json({ detail: "Request too large" }, { status: 413, headers: NO_STORE });
      }
      parts.push(part.value);
    }
    const body = new Uint8Array(bytes);
    let offset = 0;
    for (const part of parts) { body.set(part, offset); offset += part.byteLength; }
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
  } finally {
    reader.releaseLock();
  }
}
