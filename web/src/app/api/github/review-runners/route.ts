import { relayGitHubDelivery } from "@/lib/github-relay";

export const dynamic = "force-dynamic";

/** Relay a GitHub `workflow_job` delivery to the API, which holds the secret and checks the signature. */
export async function POST(request: Request): Promise<Response> {
  return relayGitHubDelivery(request, "/github/review-runners");
}
