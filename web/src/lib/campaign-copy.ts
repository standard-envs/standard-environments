import type { Campaign } from "@/data/campaigns-client";
import { DEFAULT_EFFORT_LABEL, effortLabel } from "@/lib/effort-label";

/** What every contributor agrees to by launching; the form says so before they do. */
export const PUBLIC_NAME_NOTE =
  "Your display name, these tasks' transcripts and their scores are public to every signed-in user. Your email never is. Compute is metered and not charged yet.";

/** The setup a campaign runs, as one line. */
export function campaignSetupLine(campaign: Pick<Campaign, "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort">): string {
  const effort = campaign.reasoningEffort ? ` · ${effortLabel(campaign)}` : "";
  return `${campaign.provider}/${campaign.model} · ${campaign.harness} ${campaign.harnessVersion}${effort}`;
}

/** What a filling campaign's forms say, true whether or not this pledge fills it. */
export const PLEDGE_NOTE =
  "Pledged tasks wait, ready on this credential, until every task is pledged. The pledge that takes the last open task starts every pledge at once.";

/** What a start that runs immediately says in place of the pledge note. */
export const RUN_NOW_NOTE =
  "Your tasks start as soon as you press Start campaign, and every later pledge starts as it is sent.";

/** What a pledge brings and what the campaign fixes, stated on every start and join form. */
export const OWN_ROUTE_NOTE =
  "Each pledge runs on your own API key or sign-in. The judge and its reasoning level are set when the campaign starts and are the same for every pledge. To use a different key, make another pledge.";

/** What converting an incomplete round does, said above its Start campaign. */
export const CONVERT_NOTE =
  "Starts a campaign on this round's setup. The tasks already scored on it with this judge start finished, credited to whoever ran them, and you pledge some of the rest.";

/** Why a round planned on platform funding cannot become a campaign. */
export const CONVERT_OWN_ROUTE =
  "This round ran on platform funding, and a campaign runs only on each pledger's own API key or sign-in, so it cannot become a campaign. Start a campaign from the benchmark instead.";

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
