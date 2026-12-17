import { authConfiguration } from "@/lib/auth-config";
import { readBoundedBody } from "@/lib/request-limits";

/** Relay one ask from LiteLLM's callbacks to *path* on the API, which checks the hook token; the answer is its status alone. */
export async function relayGatewayAsk(request: Request, path: string): Promise<Response> {
  const body = await readBoundedBody(request);
  if (body === null) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const token = request.headers.get("x-ge-gateway-token");
  if (token !== null) headers["x-ge-gateway-token"] = token;
  try {
    const response = await fetch(`${authConfiguration().upstream}${path}`, {
      method: "POST", headers, body: body as BodyInit, cache: "no-store", signal: AbortSignal.timeout(15_000), redirect: "error",
    });
    // Undici holds the pooled connection until an unread body is consumed or cancelled.
    await response.body?.cancel().catch(() => undefined);
    return new Response(null, { status: response.status });
  } catch {
    return new Response(null, { status: 503 });
  }
}
