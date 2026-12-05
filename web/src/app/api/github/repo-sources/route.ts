import { relayGitHubDelivery } from "@/lib/github-relay";
import { MAX_GITHUB_WEBHOOK_BYTES } from "@/lib/request-limits";

export const dynamic = "force-dynamic";

/** Relay a repo-source GitHub delivery to the API, which holds the secret and checks the signature. */
export async function POST(request: Request): Promise<Response> {
  return relayGitHubDelivery(
    request,
    "/repo-sources/github/webhook",
    MAX_GITHUB_WEBHOOK_BYTES,
  );
}
