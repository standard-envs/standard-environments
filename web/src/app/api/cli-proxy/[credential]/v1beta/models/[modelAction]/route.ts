import { forwardCliProxyRequest } from "@/app/api/cli-proxy/forward";

export const dynamic = "force-dynamic";

const GEMINI_PROXY_PATTERN =
  /^\/api\/cli-proxy\/[0-9a-f-]{36}\/v1beta\/models\/[a-zA-Z0-9][a-zA-Z0-9._-]*:(?:generateContent|streamGenerateContent|countTokens)$/;

/** Forward a native Gemini CLI proxy request without cookies or query credentials. */
export async function POST(request: Request): Promise<Response> {
  return forwardCliProxyRequest(request, {
    pattern: GEMINI_PROXY_PATTERN,
    extraHeaders: ["x-goog-api-key"],
    allowedQueryKeys: ["alt"],
  });
}
