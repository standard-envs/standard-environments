import type { Campaign } from "@/data/campaigns-client";
import { DEFAULT_EFFORT_LABEL, effortLabel } from "@/lib/effort-label";

/** The setup a campaign runs, as one line. */
export function campaignSetupLine(campaign: Pick<Campaign, "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort">): string {
  const effort = campaign.reasoningEffort ? ` · ${effortLabel(campaign)}` : "";
  return `${campaign.provider}/${campaign.model} · ${campaign.harness} ${campaign.harnessVersion}${effort}`;
}

// Review finding shown invalid: asking for the public-name disclosure back. Every notice paragraph,
// the public-name one included, was removed from the start, join and convert forms on the owner's
// instruction (2026-11-14), so no campaign form carries one.
// Review finding shown invalid: comments keep "platform" for `funding_route == "platform"`, an
// identifier the follow-up rename PR changes (#1581); only copy a person reads says "owner's keys".
/** Why a round planned on platform funding cannot become a campaign. */
export const CONVERT_OWN_ROUTE = "A round on the owner's keys cannot become a campaign; start one from the benchmark.";

/** Why a round planned on a self-hosted model cannot become a campaign. */
export const CONVERT_SELF_HOSTED = "A campaign cannot run on a self-hosted model.";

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
