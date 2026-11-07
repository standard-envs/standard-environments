import { authConfiguration } from "@/lib/auth-config";
import { MAX_BODY_BYTES } from "@/lib/request-limits";

export const dynamic = "force-dynamic";

/** The raw body, or null once it passes the shared cap (a declared length is refused before any read). */
async function readBody(request: Request): Promise<Uint8Array | null> {
  if (Number(request.headers.get("content-length")) > MAX_BODY_BYTES) return null;
  const reader = request.body?.getReader();
  if (!reader) return new Uint8Array();
  const parts: Uint8Array[] = [];
  let bytes = 0;
  try {
    while (true) {
      const part = await reader.read();
      if (part.done) break;
      bytes += part.value.byteLength;
      if (bytes > MAX_BODY_BYTES) {
        await reader.cancel();
        return null;
      }
      parts.push(part.value);
    }
  } finally {
    reader.releaseLock();
  }
  const body = new Uint8Array(bytes);
  let offset = 0;
  for (const part of parts) { body.set(part, offset); offset += part.byteLength; }
  return body;
}

/** Relay a WorkOS delivery to the API, which holds the secret and checks the signature; the answer is its status alone. */
export async function POST(request: Request): Promise<Response> {
  const body = await readBody(request);
  if (body === null) return new Response(null, { status: 413 });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const signature = request.headers.get("workos-signature");
  if (signature !== null) headers["WorkOS-Signature"] = signature;
  try {
    const response = await fetch(`${authConfiguration().upstream}/workos/webhook`, {
      method: "POST", headers, body: body as BodyInit, cache: "no-store", signal: AbortSignal.timeout(10_000), redirect: "error",
    });
    return new Response(null, { status: response.status });
  } catch {
    return new Response(null, { status: 503 });
  }
}
