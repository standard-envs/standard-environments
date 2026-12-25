import { forwardCliProxyRequest } from "@/app/api/cli-proxy/forward";

export const dynamic = "force-dynamic";

const V1_PROXY_PATTERN = /^\/api\/cli-proxy\/[0-9a-f-]{36}\/v1\/[a-z_/]+$/i;
const MODEL_LIST_PATTERN = /^\/api\/cli-proxy\/[0-9a-f-]{36}\/v1\/models$/i;

/** Forward a CLI request to the private or mediated network bound to its credential. */
export async function POST(request: Request): Promise<Response> {
  return forwardCliProxyRequest(request, { pattern: V1_PROXY_PATTERN });
}

/** Forward a CLI's question for the model list, the one call that is not a POST. */
export async function GET(request: Request): Promise<Response> {
  return forwardCliProxyRequest(request, { pattern: MODEL_LIST_PATTERN });
}
