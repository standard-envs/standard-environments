import { authConfiguration } from "@/lib/auth-config";
import { readBoundedBody } from "@/lib/request-limits";

export const dynamic = "force-dynamic";

/** The two headers Slack signs a press with; the API checks them against the raw body. */
const SIGNED = ["x-slack-signature", "x-slack-request-timestamp"] as const;

/** Relay a Slack button press to the API, which holds the signing secret and checks it; the answer is its status alone. */
export async function POST(request: Request): Promise<Response> {
  const body = await readBoundedBody(request);
  if (body === null) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/x-www-form-urlencoded" };
  for (const name of SIGNED) {
    const value = request.headers.get(name);
    if (value !== null) headers[name] = value;
  }
  try {
    const response = await fetch(`${authConfiguration().upstream}/plugin-events/slack`, {
      method: "POST", headers, body: body as BodyInit, cache: "no-store", signal: AbortSignal.timeout(10_000), redirect: "error",
    });
    // Undici holds the pooled connection until an unread body is consumed or cancelled.
    await response.body?.cancel().catch(() => undefined);
    return new Response(null, { status: response.status });
  } catch {
    return new Response(null, { status: 503 });
  }
}
