import { authConfiguration } from "@/lib/auth-config";
import { readBoundedBody } from "@/lib/request-limits";

/** Forward the exact signed Stripe payload and return the API's delivery status. */
export async function POST(request: Request): Promise<Response> {
  const body = await readBoundedBody(request);
  if (body === null) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const signature = request.headers.get("stripe-signature");
  if (signature !== null) headers["Stripe-Signature"] = signature;

  try {
    const response = await fetch(`${authConfiguration().upstream}/stripe/webhook`, {
      method: "POST",
      headers,
      body: body as BodyInit,
      cache: "no-store",
      signal: AbortSignal.timeout(10_000),
      redirect: "error",
    });
    await response.body?.cancel().catch(() => undefined);
    return new Response(null, { status: response.status });
  } catch {
    return new Response(null, { status: 503 });
  }
}
