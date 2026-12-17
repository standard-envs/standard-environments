import { relayGatewayAsk } from "@/lib/gateway-relay";

export const dynamic = "force-dynamic";

/** Relay LiteLLM's ask for a call-record switch its database lacks to the API, which checks the hook token; the answer is its status alone. */
export async function POST(request: Request): Promise<Response> {
  return relayGatewayAsk(request, "/internal/gateway/record-switch");
}
