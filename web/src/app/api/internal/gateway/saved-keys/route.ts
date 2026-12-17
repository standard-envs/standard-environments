import { relayGatewayAsk } from "@/lib/gateway-relay";

export const dynamic = "force-dynamic";

/** Relay LiteLLM's first-use ask for a saved key to the API, which checks the hook token; the answer is its status alone. */
export async function POST(request: Request): Promise<Response> {
  return relayGatewayAsk(request, "/internal/gateway/saved-keys");
}
