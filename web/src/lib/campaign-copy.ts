import type { Campaign } from "@/data/campaigns-client";

/** What every contributor agrees to by launching; the form says so before they do. */
export const PUBLIC_NAME_NOTE =
  "Your display name, these tasks' transcripts and their scores are public to every signed-in user. Your email never is. Compute is metered and not charged yet.";

/** The setup a campaign runs, as one line. */
export function campaignSetupLine(campaign: Pick<Campaign, "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort">): string {
  const effort = campaign.reasoningEffort ? ` · ${campaign.reasoningEffort}` : "";
  return `${campaign.provider}/${campaign.model} · ${campaign.harness} ${campaign.harnessVersion}${effort}`;
}
