import Link from "next/link";

import { buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { Campaign } from "@/data/campaigns-client";
import { sourceHref } from "@/data/run-groups-client";
import { CAMPAIGN_STATUS, reasoningLabel } from "@/lib/campaign-copy";
import { contributorColor, contributorInitials } from "@/lib/campaign-contributor";
import { campaignBenchmarkName, campaignSource } from "@/lib/campaign-target";
import { cn } from "@/lib/utils";

type SetupCampaign = Pick<
  Campaign,
  | "benchmark" | "benchmarkOrg" | "datasetId" | "customBenchmarkId"
  | "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort"
>;

/** A campaign's status as a chip; a status this page does not know shows as itself. */
export function CampaignStatusChip({ status }: { status: string }) {
  const known = CAMPAIGN_STATUS[status] ?? { label: status, tone: "neutral" as const };
  return <Chip tone={known.tone}>{known.label}</Chip>;
}

/** What a campaign tests, as labelled fields, the benchmark as a button to its page;
    a tile leaves out the benchmark its title names. */
export function CampaignSetupFields({
  campaign,
  compact = false,
}: {
  campaign: SetupCampaign;
  compact?: boolean;
}) {
  const benchmark: [string, string, string] = [
    "Benchmark",
    campaignBenchmarkName(campaign),
    sourceHref(campaignSource(campaign)),
  ];
  const fields: [label: string, value: string, href?: string][] = [
    ...(compact ? [] : [benchmark]),
    ["Model", `${campaign.provider}/${campaign.model}`],
    ["Harness", `${campaign.harness} ${campaign.harnessVersion}`],
    ["Reasoning", reasoningLabel(campaign.reasoningEffort)],
  ];
  return (
    <dl
      aria-label="What this campaign tests"
      className={cn("grid min-w-0 gap-x-6 gap-y-2", compact ? "grid-cols-1" : "grid-cols-2 lg:grid-cols-4")}
    >
      {fields.map(([label, value, href]) => (
        <div key={label} className={cn("min-w-0", compact && "flex items-baseline gap-2")}>
          <dt className="shrink-0 font-mono text-[10px] uppercase tracking-[0.06em] text-faint">{label}</dt>
          {/* Review finding shown invalid: a long name ellipsizes inside the button (measured
              2026-11-12: a 345px button in a 345px cell, no page overflow), and the button keeps
              its own size and weight beside the plain values so it reads as a control (UI rule 1). */}
          <dd title={value} className={cn("font-mono text-text", !href && "truncate", compact ? "text-[11.5px]" : "mt-0.5 text-[14px]")}>
            {href ? (
              <Link href={href} className={cn(buttonVariants({ size: "sm" }), "max-w-full")}>
                <span className="truncate">{value}</span>
              </Link>
            ) : (
              value
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** A contributor's round mark: their colour and initials, the same on every tile and list. */
export function ContributorMark({ contributorRef, label }: { contributorRef: string; label: string | null }) {
  return (
    <span
      aria-hidden
      className="grid size-5 shrink-0 place-items-center rounded-full font-mono text-[9px] font-semibold text-black/80"
      style={{ backgroundColor: contributorColor(contributorRef) }}
    >
      {contributorInitials(label)}
    </span>
  );
}
