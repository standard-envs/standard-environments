import { authConfiguration } from "@/lib/auth-config";
import { isEventStreamContentType, withShutdownClose } from "@/lib/api-transport";

export const dynamic = "force-dynamic";

/** Forward a CLI request to the private network bound to its credential. */
export async function POST(request: Request): Promise<Response> {
  const { pathname, search } = new URL(request.url);
  if (!/^\/api\/cli-proxy\/[0-9a-f-]{36}\/v1\/[a-z_/]+$/i.test(pathname)) {
    return new Response(null, { status: 404 });
  }
  const headers = new Headers();
  for (const name of [
    "authorization", "x-api-key", "user-agent", "originator", "session_id",
    "x-client-request-id", "x-codex-turn-metadata", "x-codex-beta-features",
    "content-type", "content-encoding", "accept", "anthropic-version", "anthropic-beta", "openai-beta",
  ]) {
    const value = request.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  const url = new URL(pathname.slice(4), authConfiguration().upstream);
  url.search = search;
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
    const sse = isEventStreamContentType(result.headers.get("content-type"));
    const body = result.body === null ? null : withShutdownClose(result.body, request.signal, sse);
    return new Response(body, { status: result.status, headers: responseHeaders });
  } catch {
    return new Response(null, { status: 502 });
  }
}
