import { authConfiguration } from "@/lib/auth-config";
import { isEventStreamContentType, withShutdownClose } from "@/lib/api-transport";

const BASE_FORWARDED_HEADERS = [
  "authorization",
  "x-api-key",
  "user-agent",
  "originator",
  "session_id",
  "x-client-request-id",
  "x-codex-turn-metadata",
  "x-codex-beta-features",
  "content-type",
  "content-encoding",
  "accept",
  "anthropic-version",
  "anthropic-beta",
  "openai-beta",
] as const;

interface ForwardOptions {
  readonly pattern: RegExp;
  readonly extraHeaders?: readonly string[];
  readonly allowedQueryKeys?: readonly string[];
}

/** Stream one validated CLI proxy request to the API without browser cookies. */
export async function forwardCliProxyRequest(
  request: Request,
  options: ForwardOptions,
): Promise<Response> {
  const parsed = new URL(request.url);
  const { pathname, search } = parsed;
  if (pathname.includes("..") || !options.pattern.test(pathname)) {
    return new Response(null, { status: 404 });
  }
  if (options.allowedQueryKeys) {
    const allowedKeys = new Set(options.allowedQueryKeys.map((key) => key.toLowerCase()));
    for (const key of parsed.searchParams.keys()) {
      if (!allowedKeys.has(key.toLowerCase())) {
        return new Response(null, { status: 403 });
      }
    }
  }
  const headers = new Headers();
  const allowed = options.extraHeaders
    ? [...BASE_FORWARDED_HEADERS, ...options.extraHeaders]
    : BASE_FORWARDED_HEADERS;
  for (const name of allowed) {
    const value = request.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  const url = new URL(pathname.slice(4), authConfiguration().upstream);
  url.search = search;
  try {
    const init: RequestInit & { duplex: "half" } = {
      method: request.method,
      body: request.body,
      headers,
      duplex: "half",
      redirect: "error",
      cache: "no-store",
      signal: request.signal,
    };
    const result = await fetch(url, init);
    const responseHeaders = new Headers();
    for (const name of ["content-type", "retry-after", "x-request-id"]) {
      const value = result.headers.get(name);
      if (value !== null) responseHeaders.set(name, value);
    }
    const sse = isEventStreamContentType(result.headers.get("content-type"));
    const body =
      result.body === null ? null : withShutdownClose(result.body, request.signal, sse);
    return new Response(body, { status: result.status, headers: responseHeaders });
  } catch {
    return new Response(null, { status: 502 });
  }
}
