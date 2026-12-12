import { authConfiguration } from "@/lib/auth-config";

export const dynamic = "force-dynamic";

/** Forward the gateway's signed stream. The API checks the hook token and reloads both secrets. */
export async function POST(request: Request): Promise<Response> {
  const headers = new Headers();
  for (const name of [
    "x-ge-gateway-token", "x-ge-credential", "x-ge-operation", "x-ge-signature",
    "content-type", "content-encoding", "accept", "anthropic-version", "anthropic-beta", "openai-beta",
  ]) {
    const value = request.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  const url = new URL("/internal/gateway/tailnet", authConfiguration().upstream);
  url.search = new URL(request.url).search;
  try {
    const init: RequestInit & { duplex: "half" } = {
      method: "POST", body: request.body, headers, duplex: "half", redirect: "error",
      cache: "no-store", signal: request.signal,
    };
    const result = await fetch(url, init);
    const responseHeaders = new Headers();
    for (const name of ["content-type", "retry-after", "x-request-id"]) {
      const value = result.headers.get(name);
      if (value !== null) responseHeaders.set(name, value);
    }
    return new Response(result.body, { status: result.status, headers: responseHeaders });
  } catch {
    return new Response(null, { status: 502 });
  }
}
