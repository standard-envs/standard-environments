import { authConfiguration } from "@/lib/auth-config";
import { readBoundedBody } from "@/lib/request-limits";

export const dynamic = "force-dynamic";

/** What names the caller and its job; no cookie goes to the API, and no other header but an MCP call's own. */
const FORWARDED_HEADERS = ["authorization", "x-refinement-job-key"] as const;

// Review, shown invalid: "`mcp` has no handler, so leave it out". A build adds the handler (ADR-0092, decision 22).
/** The API routes this passes on, each a POST; nothing else under the API's /internal is reachable here. */
const ROUTES = /^(?:jobs|notices|jobs\/[0-9a-f-]{36}\/(?:github-token|finish|notices|run|session|database|linear|mcp|eval-inputs|roles\/[a-z0-9_-]+\/(?:access|sign-in))|workflows\/[0-9a-f-]{36}\/(?:github-token|agent))$/;

/** Relay one refinement service call to the API, which checks its Google identity, and return the API's answer. */
export async function POST(request: Request, context: { params: Promise<{ path: string[] }> }): Promise<Response> {
  const path = (await context.params).path.join("/");
  if (!ROUTES.test(path)) return new Response(null, { status: 404 });
  // One step of a session can pass the shared cap, so its batch goes on unread: the API checks the caller first, then counts.
  const streamed = path.endsWith("/session");
  const body = streamed ? request.body : await readBoundedBody(request);
  if (body === null && !streamed) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  for (const name of FORWARDED_HEADERS) {
    const value = request.headers.get(name);
    if (value !== null) headers[name] = value;
  }
  // Review, shown invalid: "send `Mcp-Session-Id` back, and take GET and DELETE". The handler keeps no session
  // (ADR-0092, decision 22), so it has no id to send, and MCP lets a server answer both with 405.
  if (path.endsWith("/mcp")) {
    // MCP names the answer formats it takes and its protocol version in headers; by prefix, so one it adds later passes too.
    for (const [name, value] of request.headers) if (name === "accept" || name.startsWith("mcp-")) headers[name] = value;
  }
  try {
    // No deadline: one call may ask GitHub nine times, each with its own, and giving up early would strand a token nobody received.
    const response = await fetch(`${authConfiguration().upstream}/internal/refinement/${path}`, {
      method: "POST", headers, body: body as BodyInit, duplex: "half", cache: "no-store", signal: request.signal, redirect: "error",
    } as RequestInit);
    const type = response.headers.get("content-type");
    const retry = response.headers.get("retry-after");
    // An answer can hold a token, so nothing on the way may keep it.
    return new Response(response.body, { status: response.status, headers: { "Cache-Control": "no-store", ...(type && { "Content-Type": type }), ...(retry && { "Retry-After": retry }) } });
  } catch {
    return new Response(null, { status: 503 });
  }
}
