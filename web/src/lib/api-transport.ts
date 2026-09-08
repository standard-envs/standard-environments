/** Mirrors MAX_BUNDLE_BYTES in services/api/src/ge_api/routers/bundles.py. */
export const MAX_BUNDLE_BYTES = 256 * 1024 * 1024;

const requestHeaders = ["accept", "content-type", "range", "if-none-match", "if-modified-since", "last-event-id", "idempotency-key"];
const responseHeaders = ["content-type", "content-disposition", "content-range", "accept-ranges", "etag", "last-modified", "retry-after"];

export async function forwardAuthenticatedRequest(
  request: Request, path: string[],
  configuration: { origin: string; upstream: string },
  accessToken: string,
  fetcher: typeof fetch = fetch,
): Promise<Response> {
  const error = (status: number, message: string) => Response.json({ detail: message }, {
    status, headers: { "Cache-Control": "no-store" },
  });
  if (!accessToken) return error(401, "Sign-in required");
  if (!["GET", "HEAD"].includes(request.method) && request.headers.get("origin") !== configuration.origin) {
    return error(403, "Request origin is not allowed");
  }
  if (path.some((part) => !part || part === "." || part === ".." || part.includes("\\"))) {
    return error(400, "Invalid API path");
  }
  const url = new URL(`/${path.map(encodeURIComponent).join("/")}`, configuration.upstream);
  url.search = new URL(request.url).search;
  const headers = new Headers({ Authorization: `Bearer ${accessToken}` });
  for (const name of requestHeaders) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  // Bundle limit plus multipart framing; the API's own cap is authoritative.
  const maxBodyBytes = MAX_BUNDLE_BYTES + 1024 * 1024;
  if (Number(request.headers.get("content-length")) > maxBodyBytes) return error(413, "Request body is too large");
  let exceeded = false;
  let received = 0;
  const body = request.body?.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      received += chunk.byteLength;
      if (received > maxBodyBytes) { exceeded = true; controller.error(new Error("Request too large")); }
      else controller.enqueue(chunk);
    },
  }));
  const headerDeadline = new AbortController();
  const headerTimer = setTimeout(() => {
    headerDeadline.abort(new DOMException("API response headers timed out", "TimeoutError"));
  }, 240_000);
  try {
    const init: RequestInit & { duplex?: "half" } = {
      method: request.method, headers, cache: "no-store", redirect: "manual",
      signal: AbortSignal.any([request.signal, headerDeadline.signal]),
    };
    if (body && !["GET", "HEAD"].includes(request.method)) { init.body = body; init.duplex = "half"; }
    const upstream = await fetcher(url, init);
    clearTimeout(headerTimer);
    if (upstream.status >= 300 && upstream.status < 400 && upstream.status !== 304) {
      await upstream.body?.cancel();
      return error(502, "Unexpected API redirect");
    }
    const outgoing = new Headers({ "Cache-Control": "no-store", Vary: "Cookie" });
    for (const name of responseHeaders) {
      const value = upstream.headers.get(name);
      if (value) outgoing.set(name, value);
    }
    return new Response(upstream.body, { status: upstream.status, headers: outgoing });
  } catch {
    return error(exceeded ? 413 : 502, exceeded ? "Request body is too large" : "GE API is unavailable");
  } finally {
    clearTimeout(headerTimer);
  }
}
