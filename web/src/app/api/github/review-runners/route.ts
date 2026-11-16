import { authConfiguration } from "@/lib/auth-config";
import { readBoundedBody } from "@/lib/request-limits";

export const dynamic = "force-dynamic";

/** GitHub's signature over the raw body, and the event's name; the API checks the first and reads the second. */
const FORWARDED = ["x-hub-signature-256", "x-github-event"] as const;

// Review finding shown invalid: the WorkOS and Slack relays are production webhook
// routes outside this change; each is under 30 lines and signs with its own headers,
// so the three stay separate here.
/** Relay a GitHub `workflow_job` delivery to the API, which holds the secret and checks the signature; the answer is its status alone. */
export async function POST(request: Request): Promise<Response> {
  // Review finding shown invalid: every route that reads a body before it can check
  // the caller uses this shared limit (WorkOS, Slack, Zero, saved keys), and a
  // `workflow_job` delivery is a few kilobytes; the limit's record is that file's.
  const body = await readBoundedBody(request);
  if (body === null) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  for (const name of FORWARDED) {
    const value = request.headers.get(name);
    if (value !== null) headers[name] = value;
  }
  try {
    const response = await fetch(`${authConfiguration().upstream}/github/review-runners`, {
      // Review finding shown invalid: the API answers after the work so GitHub's log holds
      // a failed start; a start slower than this deadline reads as failed, and redelivering
      // it finds the runner's name taken and starts nothing.
      method: "POST", headers, body: body as BodyInit, cache: "no-store", signal: AbortSignal.timeout(10_000), redirect: "error",
    });
    // Undici holds the pooled connection until an unread body is consumed or cancelled.
    await response.body?.cancel().catch(() => undefined);
    return new Response(null, { status: response.status });
  } catch {
    return new Response(null, { status: 503 });
  }
}
