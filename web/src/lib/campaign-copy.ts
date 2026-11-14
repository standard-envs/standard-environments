import type { Campaign } from "@/data/campaigns-client";
import { DEFAULT_EFFORT_LABEL, effortLabel } from "@/lib/effort-label";

/** What every contributor agrees to by launching; the form says so before they do. */
export const PUBLIC_NAME_NOTE = "Your display name, transcripts and scores are public to signed-in users. Your email never is.";

/** The setup a campaign runs, as one line. */
export function campaignSetupLine(campaign: Pick<Campaign, "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort">): string {
  const effort = campaign.reasoningEffort ? ` · ${effortLabel(campaign)}` : "";
  return `${campaign.provider}/${campaign.model} · ${campaign.harness} ${campaign.harnessVersion}${effort}`;
}

/** Why a round planned on platform funding cannot become a campaign. */
export const CONVERT_OWN_ROUTE = "A round on platform funding cannot become a campaign; start one from the benchmark.";

/** How a campaign's status reads on its tile and its board. */
export const CAMPAIGN_STATUS: Readonly<Record<string, { label: string; tone: "warn" | "accent" | "ok" | "neutral" }>> = {
  filling: { label: "Filling", tone: "warn" },
  open: { label: "Running", tone: "accent" },
  complete: { label: "Complete", tone: "ok" },
  ended: { label: "Ended", tone: "neutral" },
};

/** The reasoning effort a setup runs at; none locked means the harness's own default. */
export function reasoningLabel(effort: string | null): string {
  return effort ? effortLabel({ reasoningEffort: effort }) : DEFAULT_EFFORT_LABEL;
}
