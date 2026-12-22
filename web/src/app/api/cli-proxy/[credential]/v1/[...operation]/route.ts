import { forwardCliProxyRequest } from "@/app/api/cli-proxy/forward";

export const dynamic = "force-dynamic";

const V1_PROXY_PATTERN = /^\/api\/cli-proxy\/[0-9a-f-]{36}\/v1\/[a-z_/]+$/i;

/** Forward a CLI request to the private or mediated network bound to its credential. */
export async function POST(request: Request): Promise<Response> {
  return forwardCliProxyRequest(request, { pattern: V1_PROXY_PATTERN });
}
