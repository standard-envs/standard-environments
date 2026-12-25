import { authConfiguration } from "@/lib/auth-config";
import { MAX_BODY_BYTES, readBoundedBody } from "@/lib/request-limits";

/** GitHub's signature over the raw body, the event's name and the delivery id; the API checks the first and may read the others. */
const FORWARDED = ["x-hub-signature-256", "x-github-event", "x-github-delivery"] as const;

/** Relay a signed GitHub delivery to *path* under *limit*; the API holds the secret and checks the signature, and the answer is its status alone. */
export async function relayGitHubDelivery(request: Request, path: string, limit = MAX_BODY_BYTES): Promise<Response> {
  const body = await readBoundedBody(request, limit);
  if (body === null) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  for (const name of FORWARDED) {
    const value = request.headers.get(name);
    if (value !== null) headers[name] = value;
  }
  try {
    const response = await fetch(`${authConfiguration().upstream}${path}`, {
      method: "POST", headers, body: body as BodyInit, cache: "no-store", signal: AbortSignal.timeout(10_000), redirect: "error",
    });
    // Undici holds the pooled connection until an unread body is consumed or cancelled.
    await response.body?.cancel().catch(() => undefined);
    return new Response(null, { status: response.status });
  } catch {
    return new Response(null, { status: 503 });
  }
}
